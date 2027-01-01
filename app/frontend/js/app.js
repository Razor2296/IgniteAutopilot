/* Ignite Autopilot UI: Codex layout, WhatsApp UX.
 * All model/tool text goes through renderMarkdown() (DOMPurify) or escapeHtml(); messages are
 * appended node by node (never innerHTML += on a container).
 */
(function () {
    'use strict';

    const PREFS_KEY = 'autopilot.prefs';
    const STATUS_POLL_MS = 10000;
    const EVENT_RETRY_MS = [2000, 4000, 8000];
    const LAST_RUN_KEY = 'autopilot.lastRun';
    const ACCENTS = ['#00a884', '#53bdeb', '#a78bfa', '#f472b6', '#f59e0b', '#ef4444'];
    const ICONS = {
        bolt: '<svg viewBox="0 0 24 24"><path d="M13 2 4 14h7l-1 8 9-12h-7z"/></svg>',
        folder: '<svg viewBox="0 0 24 24"><path d="M3 7a2 2 0 0 1 2-2h4l2 2h8a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z"/></svg>',
        file: '<svg viewBox="0 0 24 24"><path d="M14 3H6a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V9z"/><path d="M14 3v6h6M8 13h8M8 17h5"/></svg>',
        workspace: '<svg viewBox="0 0 24 24"><path d="M14 3H6a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V9z"/><path d="M14 3v6h6M9 14l-2 2 2 2M15 14l2 2-2 2"/></svg>',
        system: '<svg viewBox="0 0 24 24"><rect x="3" y="4" width="18" height="12" rx="2"/><path d="M8 20h8M12 16v4"/></svg>',
        email: '<svg viewBox="0 0 24 24"><rect x="3" y="5" width="18" height="14" rx="2"/><path d="m3 7 9 6 9-6"/></svg>',
        memory: '<svg viewBox="0 0 24 24"><path d="M9 3a3 3 0 0 0-3 3 3 3 0 0 0-2 5 3 3 0 0 0 2 5 3 3 0 0 0 6 1V5a2 2 0 0 0-3-2zM15 3a3 3 0 0 1 3 3 3 3 0 0 1 2 5 3 3 0 0 1-2 5 3 3 0 0 1-6 1"/></svg>',
        plug: '<svg viewBox="0 0 24 24"><path d="M9 2v6M15 2v6M6 8h12v3a6 6 0 0 1-12 0zM12 17v5"/></svg>',
        shield: '<svg viewBox="0 0 24 24"><path d="M12 3 4 6v6c0 5 3.5 8 8 9 4.5-1 8-4 8-9V6z"/></svg>',
        eye: '<svg viewBox="0 0 24 24"><path d="M2 12s3.5-7 10-7 10 7 10 7-3.5 7-10 7S2 12 2 12z"/><circle cx="12" cy="12" r="3"/></svg>',
        tick: '<svg viewBox="0 0 16 11"><path d="M1 6l3 3 6-7"/></svg>',
        ticks: '<svg viewBox="0 0 16 11"><path d="M1 6l3 3 6-7M6 9l1 1 6-8"/></svg>',
        clock: '<svg viewBox="0 0 24 24"><circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/></svg>',
    };
    // Language-dependent lists (thinking phrases, approval cards, welcome, suggestions) live in i18n.js.
    const t = window.i18n.t;
    const L = (name) => window.i18n.data(name);
    // Code arguments only appear under "Technical details": the card leads with the model's plain_summary.
    const CODE_ARGS = new Set(['command', 'sql']);
    const PATH_ARGS = new Set(['cwd', 'path']);
    const HIDDEN_ARGS = new Set(['timeout_seconds']);
    const PHRASE_ROTATE_MS = 2400;
    const MAX_RECORD_MS = 5 * 60 * 1000;
    const VOICE_BARS = [6, 10, 16, 12, 22, 14, 8, 20, 18, 12, 24, 16, 10, 18, 14, 22, 8, 12, 16, 10, 6, 14, 20, 9, 13, 7];

    const $ = (sel) => document.querySelector(sel);
    const el = (tag, cls, html) => {
        const node = document.createElement(tag);
        if (cls) node.className = cls;
        if (html != null) node.innerHTML = html;
        return node;
    };
    const escapeHtml = (text) => String(text == null ? '' : text)
        .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;').replace(/'/g, '&#39;');
    window.escapeHtml = escapeHtml;

    const state = {
        prefs: Object.assign({ theme: 'dark', accent: ACCENTS[0], projects: [], unread: {}, lastActivitySeen: 0, tts: true, showSteps: false },
            window.safeJsonParse(localStorage.getItem(PREFS_KEY), {})),
        threads: [],
        threadId: '',
        navigation: 0,
        loading: false,
        starting: false,
        drafts: new Map(),
        draft: { attachments: [] },
        project: '',
        status: null,
        run: null,
        interrupted: null,
        refreshId: 0,
        stepNodes: {},
        approvalNodes: {},
        typingNode: null,
        lastRole: '',
        phrases: [],
        phraseIndex: 0,
        phraseTimer: null,
        recorder: null,
        toolPhrase: '',
        voiceLoop: false,
        callActive: false,
        muted: false,
        speaking: false,
        bargeIn: null,
        callTimer: null,
        attachments: [],
        dropFiles: [],
        dropHandled: true,
        setup: null,
        setupNeeded: false,
        setupDismissed: false,
    };

    const SETUP_POLL_MS = 3000;

    const MAX_ATTACHMENTS = 20;
    const MAX_UPLOAD_MB = 25;
    const NATIVE_DROP_WAIT_MS = 1500;

    // ---------- Provider icons + user avatar (same assets as Ignite Chat) ----------
    const PROVIDER_ICONS = {
        anthropic: 'assets/anthropic-color.svg', openai: 'assets/openai-color.svg', gemini: 'assets/gemini-color.svg',
        grok: 'assets/grok-color.svg', deepseek: 'assets/deepseek-color.svg', kimi: 'assets/kimi-color.svg',
        msft: 'assets/msft-color.svg', perplexity: 'assets/perplexity.svg', zhipu: 'assets/zhipu-color.svg',
    };
    const AVATAR_KEY = 'autopilot.avatar';
    const AVATAR_SIZE = 256;

    function providerOf(modelId) {
        const provider = String(modelId || '').split(':')[0];
        return PROVIDER_ICONS[provider] ? provider : '';
    }

    function providerIconHtml(modelId, cls = 'prov-icon') {
        const provider = providerOf(modelId);
        return provider ? `<img class="${cls}" src="${PROVIDER_ICONS[provider]}" alt="${provider}">` : ICONS.bolt;
    }

    function setHeaderAvatar(modelId) {
        const activeModel = modelId || (selectedModel() || {}).id;
        const avatar = $('#chat-avatar');
        avatar.innerHTML = providerIconHtml(activeModel, 'avatar-img');
        avatar.classList.toggle('has-logo', !!providerOf(activeModel));
        avatar.title = modelLabel(activeModel);
    }

    function modelLabel(modelId) {
        const models = (state.status && state.status.models) || [];
        return models.find((model) => model.id === modelId)?.label || modelId || '';
    }

    function renderUserAvatar() {
        const photo = localStorage.getItem(AVATAR_KEY) || '';
        const rail = $('#rail-avatar');
        const name = state.status && state.status.profile && state.status.profile.name;
        if (photo.startsWith('data:image/')) {
            rail.innerHTML = '';
            const img = el('img');
            img.src = photo;
            img.alt = t('your_photo');
            rail.appendChild(img);
        } else {
            rail.textContent = name ? name.charAt(0).toUpperCase() : 'J';
        }
    }

    function resizePhoto(file) {
        return new Promise((resolve, reject) => {
            const reader = new FileReader();
            reader.onerror = () => reject(reader.error);
            reader.onload = () => {
                const img = new Image();
                img.onerror = () => reject(new Error('invalid image'));
                img.onload = () => {
                    const side = Math.min(img.width, img.height);
                    const canvas = document.createElement('canvas');
                    canvas.width = canvas.height = AVATAR_SIZE;
                    canvas.getContext('2d').drawImage(img, (img.width - side) / 2, (img.height - side) / 2, side, side, 0, 0, AVATAR_SIZE, AVATAR_SIZE);
                    resolve(canvas.toDataURL('image/jpeg', 0.85));
                };
                img.src = String(reader.result);
            };
            reader.readAsDataURL(file);
        });
    }

    // ---------- Model picker ----------
    function selectedModel() {
        const models = (state.status && state.status.models) || [];
        const wanted = state.prefs.model || (state.status && state.status.model) || '';
        return models.find((m) => m.id === wanted) || models.find((m) => m.id === (state.status && state.status.model)) || models[0] || null;
    }

    function renderModelPicker() {
        const current = selectedModel();
        $('#model-label').innerHTML = current ? `${providerIconHtml(current.id)}<span>${escapeHtml(current.label)}</span>` : 'Claude';
        if (!state.threadId) setHeaderAvatar(current && current.id);
        const menu = $('#model-menu');
        menu.replaceChildren();
        const groups = { anthropic: 'Anthropic', openai: 'OpenAI (Azure)', gemini: 'Google Gemini', grok: 'xAI Grok', deepseek: 'DeepSeek', kimi: 'Kimi', msft: 'Microsoft Foundry', zhipu: 'Zhipu', perplexity: 'Perplexity' };
        for (const [provider, title] of Object.entries(groups)) {
            const models = ((state.status && state.status.models) || []).filter((m) => m.provider === provider);
            if (!models.length) continue;
            menu.appendChild(el('div', 'model-group', escapeHtml(title)));
            for (const model of models) {
                const item = el('button', 'model-item' + (current && current.id === model.id ? ' active' : ''));
                item.innerHTML = `<span class="model-name">${providerIconHtml(model.id)}<span>${escapeHtml(model.label)}</span></span>`;
                item.addEventListener('click', () => {
                    state.prefs.model = model.id;
                    savePrefs();
                    menu.hidden = true;
                    renderModelPicker();
                });
                menu.appendChild(item);
            }
        }
    }

    function thinkingPhrases(text) {
        const pick = (list) => list[Math.floor(Math.random() * list.length)];
        const topical = [];
        for (const [pattern, phrases] of L('phrasesByTopic')) if (pattern.test(text || '')) topical.push(...phrases);
        return [...new Set([pick(L('phrasesStart')), ...topical.slice(0, 3), pick(L('phrasesMiddle')), pick(L('phrasesEnd'))])];
    }

    function savePrefs() { localStorage.setItem(PREFS_KEY, JSON.stringify(state.prefs)); }
    function toast(text) {
        const node = $('#toast');
        node.textContent = text;
        node.hidden = false;
        clearTimeout(toast._t);
        toast._t = setTimeout(() => { node.hidden = true; }, 3200);
    }
    function timeLabel(iso) {
        if (!iso) return '';
        const date = new Date(iso);
        if (isNaN(date)) return '';
        const now = new Date();
        if (date.toDateString() === now.toDateString()) return date.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
        const yesterday = new Date(now); yesterday.setDate(now.getDate() - 1);
        if (date.toDateString() === yesterday.toDateString()) return t('yesterday');
        return date.toLocaleDateString([], { day: '2-digit', month: '2-digit', year: '2-digit' });
    }
    const nowTime = () => new Date().toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
    const baseName = (path) => String(path || '').replace(/[\\/]+$/, '').split(/[\\/]/).pop() || path;

    // ---------- Bridge ----------
    async function api(name, ...args) {
        if (!window.pywebview || !window.pywebview.api || typeof window.pywebview.api[name] !== 'function') {
            return { error: t('bridge_missing') };
        }
        try {
            const result = await window.pywebview.api[name](...args);
            return result == null ? {} : result;
        } catch (err) {
            console.warn('[api]', name, err);
            return { error: String(err && err.message || err) };
        }
    }

    // ---------- Theme & personalization ----------
    function applyTheme() {
        document.body.classList.toggle('hide-history', !!state.prefs.hideHistory);
        document.body.classList.toggle('light', state.prefs.theme === 'light');
        document.body.classList.toggle('show-steps', !!state.prefs.showSteps);
        const accent = ACCENTS.includes(state.prefs.accent) ? state.prefs.accent : ACCENTS[0];
        document.documentElement.style.setProperty('--accent', accent);
        document.documentElement.style.setProperty('--accent-soft', accent + '29');
    }

    // ---------- Sidebar ----------
    function enableKeyboard(node) {
        node.tabIndex = 0;
        node.setAttribute('role', 'button');
        node.addEventListener('keydown', (event) => {
            if (event.key === 'Enter' || event.key === ' ') {
                event.preventDefault();
                node.click();
            }
        });
    }

    function renderProjects() {
        $('#project-chip-text').textContent = state.project ? baseName(state.project) : t('whole_pc');
        const list = $('#project-list');
        list.replaceChildren();
        const roots = (state.status && state.status.workspace_roots) || [];
        const all = [...new Set([...state.prefs.projects, ...roots])];
        const whole = el('li', 'project-item' + (state.project === '' ? ' active' : ''), ICONS.system + `<span>${escapeHtml(t('whole_pc'))}</span>`);
        enableKeyboard(whole);
        whole.addEventListener('click', () => setProject(''));
        list.appendChild(whole);
        for (const path of all) {
            const item = el('li', 'project-item' + (state.project === path ? ' active' : ''), ICONS.folder + `<span>${escapeHtml(baseName(path))}</span>`);
            item.title = path;
            enableKeyboard(item);
            item.addEventListener('click', () => setProject(path));
            list.appendChild(item);
        }
    }

    function setProject(path) {
        state.project = path;
        $('#project-chip-text').textContent = path ? baseName(path) : t('whole_pc');
        renderProjects();
        renderEmptyTitle();
    }

    function renderThreads() {
        const list = $('#thread-list');
        const query = ($('#thread-search').value || '').toLowerCase();
        list.replaceChildren();
        const runningThread = state.run && state.run.threadId;
        for (const thread of state.threads) {
            if (query && !(`${thread.title} ${thread.preview}`.toLowerCase().includes(query))) continue;
            const unread = state.prefs.unread[thread.id] || 0;
            const row = el('li', 'thread-row' + (thread.id === state.threadId ? ' active' : ''));
            const initial = thread.model ? providerIconHtml(thread.model, 'avatar-img')
                : (thread.project ? escapeHtml(baseName(thread.project).charAt(0).toUpperCase()) : ICONS.bolt);
            const typing = thread.id === runningThread;
            row.innerHTML = `
                <div class="thread-avatar">${initial}</div>
                <div class="thread-main">
                    <div class="thread-title">${escapeHtml(thread.title || t('new_task'))}</div>
                    <div class="thread-preview ${typing ? 'typing' : ''}">${typing ? escapeHtml(t('working')) : escapeHtml(thread.preview || '')}</div>
                </div>
                <div class="thread-meta ${unread ? 'has-unread' : ''}">
                    <span class="thread-time">${escapeHtml(timeLabel(thread.updated_at))}</span>
                    ${unread ? `<span class="unread">${unread}</span>` : ''}
                </div>`;
            enableKeyboard(row);
            row.addEventListener('click', () => openThread(thread.id));
            list.appendChild(row);
        }
    }

    async function refreshThreads() {
        const refresh = ++state.refreshId;
        const result = await api('threads');
        if (refresh !== state.refreshId) return;
        if (Array.isArray(result)) {
            state.threads = result;
            renderThreads();
        } else toast(t('history_unavailable'));
    }

    // ---------- Chat rendering ----------
    function clearMessages() {
        const box = $('#messages');
        box.replaceChildren($('#empty-state') || buildEmptyState());
        state.stepNodes = {};
        state.approvalNodes = {};
        state.typingNode = null;
        state.lastRole = '';
    }

    function buildEmptyState() {
        const node = el('div', 'empty-state');
        node.id = 'empty-state';
        node.innerHTML = '<div class="empty-logo"><img src="logo.png" alt="Ignite Autopilot"></div><div class="welcome" id="welcome"></div><div class="suggestions" id="suggestions"></div>';
        return node;
    }

    function greetingWord() {
        const hour = new Date().getHours();
        return t(hour < 12 ? 'good_morning' : hour < 19 ? 'good_afternoon' : 'good_evening');
    }

    // Welcome bubble for an empty task (like Ignite Chat): shown only, never stored in the thread nor sent to the model.
    function renderWelcome() {
        const box = $('#welcome');
        if (!box) return;
        const name = state.status && state.status.profile && state.status.profile.name;
        const connected = new Set(((state.status && state.status.servers) || []).filter((s) => s.connected).map((s) => s.id));
        const items = L('welcomeCapabilities').filter(([id]) => !connected.size || connected.has(id));
        const row = el('div', 'msg-row ai first');
        const bubble = el('div', 'bubble');
        const hello = el('p');
        hello.textContent = t('welcome_intro', { greeting: greetingWord(), name: name ? `, ${name}` : '' });
        const list = el('ul');
        for (const [, text] of items) {
            const li = el('li');
            li.textContent = text;
            list.appendChild(li);
        }
        const ask = el('p');
        if (state.project) {
            const link = el('u');
            link.id = 'empty-project';
            link.textContent = baseName(state.project);
            ask.append(t('welcome_project_before'), link, t('welcome_project_after'));
        } else {
            ask.textContent = t('welcome_ask');
        }
        bubble.append(hello, list, ask);
        row.appendChild(bubble);
        box.replaceChildren(row);
    }

    function renderEmptyTitle() {
        renderWelcome();
        const box = $('#suggestions');
        if (box && box.dataset.lang !== window.i18n.lang) {
            box.replaceChildren();
            box.dataset.lang = window.i18n.lang;
            for (const text of L('suggestions')) {
                const chip = el('button', 'suggestion');
                chip.textContent = text;
                chip.addEventListener('click', () => { $('#input').value = text; onInput(); $('#input').focus(); });
                box.appendChild(chip);
            }
        }
    }

    function hideEmpty() {
        const empty = $('#empty-state');
        if (empty) empty.hidden = true;
    }

    function scrollBottom() {
        const box = $('#messages');
        box.scrollTop = box.scrollHeight;
    }

    function appendBubble(role, text, opts = {}) {
        hideEmpty();
        removeTyping();
        const row = el('div', `msg-row ${role}` + (state.lastRole !== role ? ' first' : ''));
        const bubble = el('div', 'bubble');
        const body = role === 'ai' ? el('div', 'bubble-md', window.renderMarkdown(text)) : el('div', 'bubble-text');
        if (role !== 'ai') body.textContent = text;
        if (opts.attachments && opts.attachments.length) {
            const files = el('div', 'bubble-attachments');
            opts.attachments.forEach((item) => files.appendChild(attachmentChip(item)));
            bubble.appendChild(files);
        }
        const meta = el('span', 'bubble-meta', escapeHtml(opts.time ?? nowTime()));
        if (role === 'user') {
            const ticks = el('span', 'ticks' + (opts.ticks === 'read' ? ' read' : ''), opts.ticks === 'sent' ? ICONS.tick : ICONS.ticks);
            meta.appendChild(ticks);
            row.ticksNode = ticks;
        }
        body.appendChild(meta);
        bubble.appendChild(body);
        row.appendChild(bubble);
        $('#messages').appendChild(row);
        if (role === 'ai' && window.hljs) bubble.querySelectorAll('pre code').forEach((block) => window.hljs.highlightElement(block));
        bubble.querySelectorAll('a[href]').forEach((link) => link.addEventListener('click', (ev) => { ev.preventDefault(); api('open_external', link.href); }));
        state.lastRole = role;
        scrollBottom();
        return row;
    }

    // ---------- Attachments (pick, drag and drop, paste) ----------
    function formatSize(bytes) {
        if (!bytes) return '';
        if (bytes < 1024) return `${bytes} B`;
        if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
        return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
    }

    function attachmentKind(item) {
        if (item.kind === 'folder') return 'folder';
        const ext = String(item.name || '').split('.').pop().toLowerCase();
        if (['png', 'jpg', 'jpeg', 'gif', 'webp', 'bmp', 'svg', 'heic'].includes(ext)) return 'image';
        if (ext === 'pdf') return 'pdf';
        if (['doc', 'docx', 'rtf', 'odt'].includes(ext)) return 'word';
        if (['xls', 'xlsx', 'csv', 'ods'].includes(ext)) return 'excel';
        if (['ppt', 'pptx', 'odp'].includes(ext)) return 'powerpoint';
        return 'file';
    }

    function attachmentChip(item, onRemove) {
        const kind = attachmentKind(item);
        const chip = el('div', `att-chip att-${kind}`);
        chip.title = item.path || item.name || '';
        chip.appendChild(el('span', 'att-icon', kind === 'folder' ? ICONS.folder : ICONS.file));
        const info = el('span', 'att-info');
        const name = el('span', 'att-name');
        name.textContent = item.name || item.path;
        const meta = el('span', 'att-meta');
        meta.textContent = kind === 'folder' ? t('folder') : [String(item.name || '').split('.').pop().toUpperCase(), formatSize(item.size)].filter(Boolean).join(' · ');
        info.append(name, meta);
        chip.appendChild(info);
        if (onRemove) {
            const remove = el('button', 'att-remove', '&times;');
            remove.title = t('remove');
            remove.addEventListener('click', (ev) => { ev.stopPropagation(); onRemove(); });
            chip.appendChild(remove);
        }
        return chip;
    }

    function renderAttachments() {
        const box = $('#attachments');
        box.replaceChildren(...state.attachments.map((item, index) => attachmentChip(item, () => {
            state.attachments.splice(index, 1);
            renderAttachments();
        })));
        box.hidden = !state.attachments.length;
        onInput();
    }

    function addAttachments(items, draft = state.draft) {
        const target = draft === state.draft ? state.attachments : draft.attachments;
        for (const item of items || []) {
            if (!item || !item.path || target.some((a) => a.path === item.path)) continue;
            if (target.length >= MAX_ATTACHMENTS) { toast(t('max_attachments', { count: MAX_ATTACHMENTS })); break; }
            target.push(item);
        }
        if (draft !== state.draft) return;
        renderAttachments();
        $('#input').focus();
    }

    async function attachFrom(request, draft = state.draft) {
        const result = await request;
        if (result.error) { toast(result.error); return; }
        addAttachments(result.attachments || (result.attachment ? [result.attachment] : []), draft);
    }

    function readAsDataUrl(file) {
        return new Promise((resolve, reject) => {
            const reader = new FileReader();
            reader.onload = () => resolve(String(reader.result || ''));
            reader.onerror = () => reject(reader.error);
            reader.readAsDataURL(file);
        });
    }

    async function uploadFiles(files, draft = state.draft) {
        for (const file of files) {
            if (file.size > MAX_UPLOAD_MB * 1024 * 1024) { toast(t('too_big', { name: file.name, mb: MAX_UPLOAD_MB })); continue; }
            try {
                await attachFrom(api('upload_file', file.name, await readAsDataUrl(file)), draft);
            } catch (err) {
                console.warn('[attach] read failed', file.name, err);
                toast(t('read_failed', { name: file.name }));
            }
        }
    }

    function pastedName(file) {
        if (file.name && file.name !== 'image.png') return file.name;
        const stamp = new Date().toISOString().slice(0, 19).replace(/[-:T]/g, '');
        return `${t('screenshot')}_${stamp}.${(file.type.split('/')[1] || 'png').replace('jpeg', 'jpg')}`;
    }

    function hasDraggedFiles(ev) {
        return !!(ev.dataTransfer && Array.from(ev.dataTransfer.types || []).includes('Files'));
    }

    window.autopilotNativeDrop = (items) => {
        if (state.dropHandled || !state.dropDraft) return;
        state.dropHandled = true;
        const paths = (items || []).filter((item) => item.path).map((item) => item.path);
        const missing = (items || []).filter((item) => !item.path).map((item) => item.name);
        if (paths.length) attachFrom(api('attach_paths', paths), state.dropDraft);
        const files = state.dropFiles.filter((file) => missing.includes(file.name));
        if (files.length) uploadFiles(files, state.dropDraft);
    };

    function wireAttachments() {
        const menu = $('#attach-menu');
        $('#attach-btn').addEventListener('click', (ev) => { ev.stopPropagation(); menu.hidden = !menu.hidden; });
        menu.addEventListener('click', (ev) => {
            const item = ev.target.closest('.attach-item');
            if (!item) return;
            menu.hidden = true;
            attachFrom(api(item.dataset.attach === 'folder' ? 'pick_attachment_folder' : 'pick_files'));
        });
        document.addEventListener('click', (ev) => { if (!ev.target.closest('.attach-wrap')) menu.hidden = true; });
        document.addEventListener('keydown', (ev) => { if (ev.key === 'Escape') menu.hidden = true; });

        const overlay = $('#drop-overlay');
        let depth = 0;
        window.addEventListener('dragenter', (ev) => {
            if (!hasDraggedFiles(ev)) return;
            ev.preventDefault();
            depth += 1;
            overlay.hidden = false;
        });
        window.addEventListener('dragover', (ev) => {
            if (!hasDraggedFiles(ev)) return;
            ev.preventDefault();
            ev.dataTransfer.dropEffect = 'copy';
        });
        window.addEventListener('dragleave', () => {
            depth = Math.max(0, depth - 1);
            if (!depth) overlay.hidden = true;
        });
        window.addEventListener('drop', (ev) => {
            if (!hasDraggedFiles(ev)) return;
            ev.preventDefault();
            depth = 0;
            overlay.hidden = true;
            const files = state.dropFiles = Array.from(ev.dataTransfer.files || []);
            const draft = state.dropDraft = state.draft;
            state.dropHandled = false;
            setTimeout(() => {
                if (state.dropFiles !== files || state.dropHandled) return;
                state.dropHandled = true;
                uploadFiles(files.filter((file) => file.size > 0 || file.type), draft);
            }, NATIVE_DROP_WAIT_MS);
        });

        document.addEventListener('paste', async (ev) => {
            const data = ev.clipboardData;
            const files = Array.from((data && data.files) || []);
            if (!files.length && !Array.from((data && data.types) || []).includes('Files')) return;
            ev.preventDefault();
            const draft = state.draft;
            const paths = await api('clipboard_paths');
            if (Array.isArray(paths) && paths.length) { attachFrom(api('attach_paths', paths), draft); return; }
            uploadFiles(files.map((file) => new File([file], pastedName(file), { type: file.type })), draft);
        });
    }

    // ---------- First-run setup (model keys through Azure CLI + Key Vault) ----------
    function setStep(id, mode, detail) {
        const step = $(`#${id}`);
        step.className = `setup-step ${mode}`;
        step.querySelector('.step-detail').textContent = detail;
    }

    function renderSetup() {
        const s = state.setup || {};
        $('#setup-overlay').hidden = !state.setupNeeded || state.setupDismissed;
        if ($('#setup-overlay').hidden) return;
        const job = s.job || '';
        setStep('step-cli', job === 'install' ? 'busy' : (s.az_installed ? 'ok' : 'todo'),
            t(job === 'install' ? 'setup_installing' : (s.az_installed ? 'setup_installed' : 'setup_not_installed')));
        const vaultDenied = !!s.account && !s.vault_ok;
        setStep('step-login', job === 'login' ? 'busy' : (s.account ? (vaultDenied ? 'bad' : 'ok') : 'todo'),
            job === 'login' ? t('setup_login_busy')
                : s.account ? (vaultDenied ? t('setup_denied', { account: s.account, vault: s.vault }) : s.account)
                    : t('setup_login_hint'));
        const ready = (s.providers_ready || []).join(', ');
        setStep('step-vault', s.ready ? 'ok' : (s.vault_ok ? 'bad' : 'todo'),
            s.ready ? t('setup_ready', { list: ready }) : s.vault_ok ? t('setup_missing', { provider: s.default_provider, vault: s.vault }) : t('setup_pending', { vault: s.vault || t('setup_your_vault') }));
        $('#setup-install').hidden = !!s.az_installed;
        $('#setup-login').hidden = !s.az_installed || (!!s.account && !vaultDenied);
        $('#setup-login').textContent = t(vaultDenied ? 'setup_switch' : 'setup_login');
        $('#setup-install').disabled = $('#setup-login').disabled = $('#setup-recheck').disabled = !!job;
        $('#setup-download').hidden = !!s.az_installed;
        $('#setup-error').hidden = !s.job_error;
        $('#setup-error').textContent = s.job_error || '';
    }

    async function checkSetup(full) {
        const result = await api('setup_status', !!full);
        if (result.error) {
            if (result.offline) setTimeout(() => checkSetup(full), SETUP_POLL_MS * 3);
            return;
        }
        state.setup = result;
        if (!result.ready) state.setupNeeded = true;
        renderSetup();
        if (result.job) { setTimeout(() => checkSetup(true), SETUP_POLL_MS); return; }
        if (result.ready && state.setupNeeded) finishSetup();
    }

    async function finishSetup() {
        setStep('step-vault', 'busy', t('setup_restarting'));
        const restarted = await api('restart_engine');
        state.setupNeeded = false;
        renderSetup();
        toast(t(restarted === true ? 'setup_done' : 'setup_reopen'));
        refreshStatus();
    }

    function wireSetup() {
        const startJob = async (name) => {
            const result = await api(name);
            if (result.error) { toast(result.error); return; }
            checkSetup(true);
        };
        $('#setup-install').addEventListener('click', () => startJob('setup_install_cli'));
        $('#setup-login').addEventListener('click', () => startJob('setup_login'));
        $('#setup-recheck').addEventListener('click', () => {
            setStep('step-vault', 'busy', t('setup_checking'));
            checkSetup(true);
        });
        $('#setup-later').addEventListener('click', () => { state.setupDismissed = true; renderSetup(); });
        $('#setup-download').addEventListener('click', () => api('open_external', (state.setup && state.setup.download_url) || 'https://aka.ms/installazurecliwindowsx64'));
    }

    function setTicks(row, mode) {
        if (!row || !row.ticksNode) return;
        row.ticksNode.className = 'ticks' + (mode === 'read' ? ' read' : '');
        row.ticksNode.innerHTML = mode === 'sent' ? ICONS.tick : ICONS.ticks;
    }

    function setTypingPhrase(text) {
        const node = state.typingNode && state.typingNode.querySelector('.typing-phrase');
        if (node) node.textContent = text;
        const sub = $('#chat-sub');
        if (sub && state.run && state.run.threadId === state.threadId && !state.run.waiting) sub.textContent = text;
        if (!state.speaking && !state.recorder) setCallStatus(text);
    }

    function showTyping(phrase) {
        if (!state.typingNode) {
            hideEmpty();
            const row = el('div', 'msg-row ai typing-row' + (state.lastRole !== 'ai' ? ' first' : ''));
            row.innerHTML = '<div class="bubble"><span class="dots"><i></i><i></i><i></i></span><span class="typing-phrase"></span></div>';
            $('#messages').appendChild(row);
            state.typingNode = row;
            scrollBottom();
        }
        if (phrase) {
            setTypingPhrase(phrase);
        } else if (state.phrases.length) {
            setTypingPhrase(state.phrases[Math.min(state.phraseIndex, state.phrases.length - 1)]);
        }
        if (!state.phraseTimer) {
            state.phraseTimer = setInterval(() => {
                if (!state.phrases.length || state.toolPhrase) return;
                state.phraseIndex = Math.min(state.phraseIndex + 1, state.phrases.length - 1);
                setTypingPhrase(state.phrases[state.phraseIndex]);
            }, PHRASE_ROTATE_MS);
        }
    }

    function removeTyping() {
        if (state.typingNode) { state.typingNode.remove(); state.typingNode = null; }
        if (state.phraseTimer) { clearInterval(state.phraseTimer); state.phraseTimer = null; }
    }

    function appendStep(data, done) {
        hideEmpty();
        removeTyping();
        const server = data.server || String(data.name || '').split('__')[0];
        const tool = data.tool || String(data.name || '').split('__').slice(1).join('__');
        const node = el('div', `step risk-${escapeHtml(data.risk || 'read')}`);
        node.innerHTML = `
            <div class="step-head">
                <span class="step-icon">${ICONS[server] || ICONS.plug}</span>
                <span class="step-name"><b>${escapeHtml(server)}</b> · ${escapeHtml(tool)}</span>
                <span class="chip running">${done ? '' : escapeHtml(t('step_running'))}</span>
            </div>
            <div class="step-body">
                <div class="step-label">${escapeHtml(t('step_input'))}</div><pre class="step-in"></pre>
                <div class="step-label">${escapeHtml(t('step_result'))}</div><pre class="step-out">…</pre>
            </div>`;
        node.querySelector('.step-in').textContent = data.input || '';
        node.querySelector('.step-head').addEventListener('click', () => node.classList.toggle('open'));
        $('#messages').appendChild(node);
        if (data.call_id) state.stepNodes[data.call_id] = node;
        if (done) finishStep(node, data.status, data.output);
        if (state.prefs.showSteps) state.lastRole = 'step';
        scrollBottom();
        return node;
    }

    function finishStep(node, status, output) {
        if (!node) return;
        const chip = node.querySelector('.chip');
        const labels = { ok: t('step_ok'), error: t('step_error'), denied: t('step_denied') };
        chip.className = `chip ${status}`;
        chip.textContent = labels[status] || status;
        node.querySelector('.step-out').textContent = output || '';
    }

    function approvalArguments(data) {
        if (data.arguments && typeof data.arguments === 'object') return data.arguments;
        return window.safeJsonParse(data.input, null);
    }

    function argumentValueNode(key, value) {
        const span = el('span', 'approval-value');
        if (PATH_ARGS.has(key) && typeof value === 'string') {
            const parts = value.split(/[\\/]/).filter(Boolean);
            const strong = el('b');
            strong.textContent = parts[parts.length - 1] || value;
            const full = el('span', 'approval-path');
            full.textContent = value;
            span.append(strong, full);
            return span;
        }
        if (Array.isArray(value)) span.textContent = value.map((item) => (typeof item === 'object' ? JSON.stringify(item) : String(item))).join(', ');
        else if (value && typeof value === 'object') span.textContent = JSON.stringify(value);
        else if (typeof value === 'boolean') span.textContent = t(value ? 'yes' : 'no');
        else span.textContent = String(value);
        return span;
    }

    function markApprovalResolved(node, approved) {
        if (!node || node.classList.contains('resolved')) return;
        node.classList.add('resolved', approved ? 'approved' : 'denied');
        node.querySelector('.approval-outcome').textContent = t(approved ? 'approved' : 'denied');
        node.addEventListener('click', (event) => {
            if (event.target.closest('summary, .approval-tech')) return;
            node.classList.toggle('open');
        });
    }

    async function showProposals() {
        const dialog = $('#proposal-list');
        const cards = $('#proposal-cards');
        cards.textContent = '…';
        dialog.showModal();
        const result = await api('pending_reconciliations');
        cards.textContent = result.error || (result.proposals?.length ? '' : t('no_proposals'));
        const outcomes = new Map([
            ['matched', t('proposal_matched')], ['pending', t('proposal_pending')],
            ['review', t('proposal_review')], ['unidentified', t('proposal_unidentified')],
            ['unusable', t('proposal_unusable')], ['not_in_registry', t('proposal_unregistered')],
            ['no_charge', t('proposal_no_charge')], ['bank_charge', t('proposal_bank_charge')],
        ]);
        for (const proposal of result.proposals || []) {
            const details = proposal.items.map(row => [
                outcomes.get(row.outcome) || '',
                row.invoice_number, row.payment_reference, row.invoice_total ?? row.payment_amount, row.currency, row.payment_date
            ].filter(value => value != null && value !== '').join(' · ')).filter(Boolean);
            appendApproval(proposal.run_id, {
                call_id: proposal.pending_decision.call_id, risk: 'write', proposal_release: true,
                summary: t(proposal.is_test ? 'test_proposal' : 'live_proposal') + ' · ' +
                    new Date(proposal.process_start || proposal.started_at).toLocaleString() +
                    (proposal.process_hash ? ' · #' + proposal.process_hash : ''),
                first_approver: proposal.first_approver, description: proposal.message, server_title: 'Autopilot', arguments: {}, details,
            }, cards);
        }
    }

    function appendApproval(runId, data, container = null) {
        if (!container) removeTyping();
        const node = el('div', `approval risk-${escapeHtml(data.risk || '')}`);
        node.innerHTML = `
            <div class="approval-head">
                <span class="approval-icon">${ICONS.shield}</span>
                <div class="approval-heading"><div class="approval-title"></div><div class="approval-sub"></div></div>
                <span class="approval-outcome"></span>
            </div>
            <div class="approval-args"></div>
            <details class="approval-tech"><summary>${escapeHtml(t('tech_details'))}</summary><pre></pre></details>
            <div class="approval-actions">
                <button class="btn ghost" data-ok="0">${escapeHtml(t('deny'))}</button>
                <button class="btn primary" data-ok="1">${escapeHtml(t('approve'))}</button>
            </div>`;
        const tool = data.tool || String(data.name || '').split('__')[1] || data.name;
        const serverTitle = data.server_title || data.server || String(data.name || '').split('__')[0];
        const actionLabel = L('actionLabels')[data.name] || data.description || t('use_tool', { tool, server: serverTitle });
        node.querySelector('.approval-title').textContent = data.summary || actionLabel;
        node.querySelector('.approval-sub').textContent = [data.summary ? actionLabel : '', serverTitle, L('riskNotes')[data.risk]].filter(Boolean).join(' · ');
        if (data.proposal_release) {
            node.querySelector('[data-ok="0"]').textContent = t('reject_proposal');
            node.querySelector('[data-ok="1"]').textContent = t(data.first_approver ? 'release_proposal' : 'first_vote');
            const reason = el('input', 'approval-reason');
            reason.placeholder = t('vote_reason');
            reason.setAttribute('aria-label', reason.placeholder);
            node.querySelector('.approval-actions').before(reason);
            if (data.first_approver) node.querySelector('.approval-sub').textContent = t('first_voter') + ' · ' + data.first_approver;
        }
        const args = approvalArguments(data);
        const box = node.querySelector('.approval-args');
        for (const detail of data.details || []) {
            const line = el('div', 'approval-row');
            line.textContent = detail;
            box.appendChild(line);
        }
        if (args && typeof args === 'object') {
            for (const [key, value] of Object.entries(args)) {
                if (HIDDEN_ARGS.has(key) || CODE_ARGS.has(key) || value === '' || value == null) continue;
                const row = el('div', 'approval-row');
                const label = el('span', 'approval-label');
                label.textContent = L('argLabels')[key] || key.replace(/_/g, ' ');
                row.append(label, argumentValueNode(key, value));
                box.appendChild(row);
            }
        }
        node.querySelector('.approval-tech pre').textContent = args ? JSON.stringify(args, null, 2) : (data.input || '');
        node.querySelectorAll('button[data-ok]').forEach((btn) => btn.addEventListener('click', async () => {
            const approved = btn.dataset.ok === '1';
            node.querySelectorAll('button[data-ok]').forEach((b) => { b.disabled = true; });
            const reason = node.querySelector('.approval-reason')?.value.trim();
            if (data.proposal_release && !reason) {
                node.querySelectorAll('button[data-ok]').forEach((b) => { b.disabled = false; });
                toast(t('vote_reason'));
                return;
            }
            const result = await api('decide', runId, data.call_id, approved, reason || '');
            if (result.error) {
                if (container && data.proposal_release && result.status === 403) {
                    node.querySelector('.approval-sub').textContent = t('proposal_unchanged');
                    node.querySelector('.approval-actions').remove();
                    node.querySelector('.approval-reason')?.remove();
                    return;
                }
                node.querySelectorAll('button[data-ok]').forEach((b) => { b.disabled = false; });
                toast(result.error);
                return;
            }
            if (result.confirmation_required) {
                node.querySelector('.approval-title').textContent = result.message;
                node.querySelector('.approval-actions').remove();
                node.querySelector('.approval-reason')?.remove();
            } else markApprovalResolved(node, approved);
            if (result.message) toast(result.message);
        }));
        if (container) {
            container.appendChild(node);
            return;
        }
        $('#messages').appendChild(node);
        state.approvalNodes[data.call_id] = node;
        state.lastRole = 'step';
        scrollBottom();
    }

    function appendError(text) {
        removeTyping();
        const node = el('div', 'error-row');
        node.textContent = text;
        $('#messages').appendChild(node);
        state.lastRole = '';
        scrollBottom();
    }

    // ---------- Voice notes (Ignite Chat WhatsApp player) ----------
    const fmtDuration = (seconds) => {
        const s = Math.max(0, Math.round(seconds || 0));
        return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, '0')}`;
    };
    const MIC_ICON = '<svg viewBox="0 0 24 24"><rect x="9" y="3" width="6" height="11" rx="3"/><path d="M5 11a7 7 0 0 0 14 0M12 18v3"/></svg>';
    const PLAY_ICON = '<svg viewBox="0 0 24 24"><path d="M8 5v14l11-7z"/></svg>';
    const PAUSE_ICON = '<svg viewBox="0 0 24 24"><path d="M6 19h4V5H6zm8-14v14h4V5z"/></svg>';

    function voiceLoader(voiceId) {
        if (!voiceId) return null;
        return async () => {
            const note = await api('voice_note', voiceId);
            return note && note.audio_base64 ? `data:${note.mime_type};base64,${note.audio_base64}` : '';
        };
    }

    function buildVoiceNote(audioUrl, durationSeconds, loader) {
        const wrap = el('div', 'voice-note');
        wrap.innerHTML = `
            <button class="voice-play" title="${escapeHtml(t('play'))}">${PLAY_ICON}</button>
            <div class="voice-wave">${VOICE_BARS.map((h) => `<i style="height:${h}px"></i>`).join('')}</div>
            <div class="voice-side"><span class="voice-mic">${MIC_ICON}</span><span class="voice-speed">1x</span></div>`;
        const bars = [...wrap.querySelectorAll('.voice-wave i')];
        const playBtn = wrap.querySelector('.voice-play');
        const speedBtn = wrap.querySelector('.voice-speed');
        const duration = el('div', 'voice-duration', escapeHtml(fmtDuration(durationSeconds)));
        if (!audioUrl && !loader) {
            playBtn.disabled = true;
            playBtn.style.opacity = '.4';
            return { node: wrap, duration };
        }
        const audio = new Audio(audioUrl || undefined);
        let loaded = !!audioUrl;
        const paint = () => {
            const total = isFinite(audio.duration) && audio.duration > 0 ? audio.duration : durationSeconds || 1;
            const ratio = audio.currentTime / total;
            bars.forEach((bar, index) => bar.classList.toggle('played', index / bars.length < ratio));
            duration.textContent = fmtDuration(audio.paused && audio.currentTime === 0 ? total : audio.currentTime);
        };
        audio.addEventListener('timeupdate', paint);
        audio.addEventListener('ended', () => { playBtn.innerHTML = PLAY_ICON; audio.currentTime = 0; paint(); });
        playBtn.addEventListener('click', async () => {
            if (!loaded) {
                const src = await loader();
                if (!src) { toast(t('voice_gone')); return; }
                audio.src = src;
                loaded = true;
            }
            if (audio.paused) {
                document.querySelectorAll('audio').forEach((other) => other !== audio && other.pause());
                window.speechSynthesis && window.speechSynthesis.cancel();
                audio.play();
                playBtn.innerHTML = PAUSE_ICON;
            } else {
                audio.pause();
                playBtn.innerHTML = PLAY_ICON;
            }
        });
        wrap.querySelector('.voice-wave').addEventListener('click', (ev) => {
            const rect = ev.currentTarget.getBoundingClientRect();
            const total = isFinite(audio.duration) ? audio.duration : durationSeconds;
            if (total) { audio.currentTime = ((ev.clientX - rect.left) / rect.width) * total; paint(); }
        });
        speedBtn.addEventListener('click', () => {
            const next = { 1: 1.5, 1.5: 2, 2: 1 }[audio.playbackRate] || 1;
            audio.playbackRate = next;
            speedBtn.textContent = `${next}x`;
        });
        return { node: wrap, duration };
    }

    function appendVoiceBubble(audioUrl, durationSeconds, loader, opts = {}) {
        hideEmpty();
        removeTyping();
        const row = el('div', 'msg-row user' + (state.lastRole !== 'user' ? ' first' : ''));
        const bubble = el('div', 'bubble');
        const { node, duration } = buildVoiceNote(audioUrl, durationSeconds, loader);
        bubble.appendChild(node);
        const meta = el('span', 'bubble-meta', escapeHtml(opts.time ?? nowTime()));
        const ticks = el('span', 'ticks' + (opts.ticks === 'read' ? ' read' : ''), opts.ticks === 'sent' ? ICONS.tick : ICONS.ticks);
        meta.appendChild(ticks);
        const footer = el('div');
        footer.appendChild(duration);
        footer.appendChild(meta);
        footer.style.display = 'flex';
        footer.style.justifyContent = 'space-between';
        footer.style.alignItems = 'center';
        bubble.appendChild(footer);
        row.appendChild(bubble);
        row.ticksNode = ticks;
        $('#messages').appendChild(row);
        state.lastRole = 'user';
        scrollBottom();
        return row;
    }

    function blobToBase64(blob) {
        return new Promise((resolve, reject) => {
            const reader = new FileReader();
            reader.onload = () => resolve(String(reader.result).split(',')[1] || '');
            reader.onerror = () => reject(reader.error);
            reader.readAsDataURL(blob);
        });
    }

    // Ignite Chat mic behaviour: VAD auto-send on silence, continuous voice loop, barge-in, call mode.
    const VOICE = {
        rmsThreshold: 0.018,        // speech energy (time-domain RMS)
        speechFrames: 4,            // 4 x 50 ms of sound = the user started talking
        silenceMs: 1800,            // pause after speech that sends the note
        silenceCallMs: 1200,        // shorter in call mode
        noSpeechMs: 12000,          // loop listening with no speech gives up (not in calls)
        bargeInRms: 0.06,           // louder threshold while Autopilot is speaking (echo-cancelled mic)
        bargeInFrames: 6,
    };
    let micStream = null;

    async function getMicStream() {
        if (micStream && micStream.getAudioTracks().some((track) => track.readyState === 'live')) {
            micStream.getAudioTracks().forEach((track) => { track.enabled = true; });
            return micStream;
        }
        micStream = await navigator.mediaDevices.getUserMedia({ audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true } });
        return micStream;
    }

    function releaseMic() {
        if (micStream) micStream.getTracks().forEach((track) => track.stop());
        micStream = null;
    }

    function rmsOf(analyser, buffer) {
        analyser.getFloatTimeDomainData(buffer);
        let sum = 0;
        for (let i = 0; i < buffer.length; i++) sum += buffer[i] * buffer[i];
        return Math.sqrt(sum / buffer.length);
    }

    function pushWaveBar(container, rms, maxHeight, keep) {
        if (!container) return;
        const bar = el('i');
        bar.style.height = `${Math.max(3, Math.min(maxHeight, rms * 900))}px`;
        container.appendChild(bar);
        while (container.childElementCount > keep) container.firstChild.remove();
    }

    async function startRecording(opts = {}) {
        if (state.recorder || state.run || state.starting || state.loading) return;
        const draft = state.draft;
        stopBargeInMonitor();
        window.speechSynthesis && window.speechSynthesis.cancel();
        state.speaking = false;
        let stream;
        try {
            stream = await getMicStream();
        } catch (err) {
            console.warn('[voice] microphone unavailable', err);
            state.voiceLoop = false;
            toast(t('mic_failed'));
            if (state.callActive) endCall();
            return;
        }
        if (draft !== state.draft) { releaseMic(); return; }
        const mime = MediaRecorder.isTypeSupported('audio/webm;codecs=opus') ? 'audio/webm;codecs=opus' : 'audio/webm';
        const recorder = new MediaRecorder(stream, { mimeType: mime });
        const chunks = [];
        recorder.ondataavailable = (ev) => { if (ev.data && ev.data.size) chunks.push(ev.data); };
        const ctx = new AudioContext();
        const analyser = ctx.createAnalyser();
        analyser.fftSize = 1024;
        ctx.createMediaStreamSource(stream).connect(analyser);
        const buffer = new Float32Array(analyser.fftSize);
        const started = Date.now();
        const rec = { draft, recorder, ctx, chunks, started, mime, hasSpoken: false, speechRun: 0, lastSound: Date.now() };
        $('#rec-wave').replaceChildren();
        rec.tick = setInterval(() => {
            const rms = state.muted ? 0 : rmsOf(analyser, buffer);
            pushWaveBar($('#rec-wave'), rms, 28, 90);
            pushWaveBar($('#call-wave'), rms, 40, 32);
            $('#rec-time').textContent = fmtDuration((Date.now() - started) / 1000);
            if (rms > VOICE.rmsThreshold) {
                rec.speechRun += 1;
                if (rec.speechRun >= VOICE.speechFrames) rec.hasSpoken = true;
                if (rec.hasSpoken) rec.lastSound = Date.now();
            } else {
                rec.speechRun = 0;
            }
            const silence = Date.now() - rec.lastSound;
            if (rec.hasSpoken && silence > (state.callActive ? VOICE.silenceCallMs : VOICE.silenceMs)) stopRecording(true);
            else if (!rec.hasSpoken && !state.callActive && opts.fromLoop && Date.now() - started > VOICE.noSpeechMs) { state.voiceLoop = false; stopRecording(false); }
            else if (Date.now() - started > MAX_RECORD_MS) stopRecording(true);
        }, 50);
        state.recorder = rec;
        recorder.start(250);
        setCallStatus(t('listening'));
        if (!state.callActive) {
            $('#composer').classList.add('recording');
            $('#recording-bar').hidden = false;
        }
        $('#mic-btn').classList.toggle('loop', state.voiceLoop);
    }

    async function stopRecording(sendIt) {
        const rec = state.recorder;
        if (!rec) return;
        state.recorder = null;
        clearInterval(rec.tick);
        $('#composer').classList.remove('recording');
        $('#recording-bar').hidden = true;
        const stopped = new Promise((resolve) => { rec.recorder.onstop = resolve; });
        try { rec.recorder.stop(); } catch (err) { console.warn('[voice] stop failed', err); }
        await stopped;
        rec.ctx.close();
        if (!sendIt || rec.draft !== state.draft) {
            if (!state.callActive) { state.voiceLoop = false; releaseMic(); }
            $('#mic-btn').classList.remove('loop');
            return;
        }
        const seconds = (Date.now() - rec.started) / 1000;
        const blob = new Blob(rec.chunks, { type: rec.mime });
        if (!rec.hasSpoken || seconds < 0.6 || blob.size < 1500) {
            // Silent capture: a call keeps listening; a single voice note just ends.
            if (state.callActive) setTimeout(() => startRecording({ fromLoop: true }), 250);
            else releaseMic();
            return;
        }
        if (!state.callActive) releaseMic();
        setCallStatus(t('thinking'));
        const row = appendVoiceBubble(URL.createObjectURL(blob), seconds, null, { ticks: 'sent' });
        const result = await api('transcribe', await blobToBase64(blob), rec.mime);
        if (rec.draft !== state.draft) return;
        const text = (result && result.text || '').trim();
        if (result.error || !text) {
            row.remove();
            toast(result.error || t('not_understood'));
            if (state.callActive) setTimeout(() => startRecording({ fromLoop: true }), 400);
            return;
        }
        send(text, { voice: true, userRow: row, voiceId: result.voice_id || '', seconds });
    }

    function resumeVoiceLoop() {
        if (!(state.voiceLoop || state.callActive) || state.run || state.recorder) return;
        startRecording({ fromLoop: true });
    }

    // While Autopilot speaks, keep "ears" open so the user can interrupt (barge-in).
    async function startBargeInMonitor() {
        if (state.bargeIn || !(state.voiceLoop || state.callActive)) return;
        let stream;
        try { stream = await getMicStream(); } catch (err) { return; }
        const ctx = new AudioContext();
        const analyser = ctx.createAnalyser();
        analyser.fftSize = 1024;
        ctx.createMediaStreamSource(stream).connect(analyser);
        const buffer = new Float32Array(analyser.fftSize);
        let loud = 0;
        const tick = setInterval(() => {
            if (state.muted) return;
            const rms = rmsOf(analyser, buffer);
            pushWaveBar($('#call-wave'), rms, 40, 32);
            loud = rms > VOICE.bargeInRms ? loud + 1 : 0;
            if (loud >= VOICE.bargeInFrames) {
                stopBargeInMonitor();
                startRecording({ fromLoop: true });
            }
        }, 50);
        state.bargeIn = { ctx, tick };
    }

    function stopBargeInMonitor() {
        if (!state.bargeIn) return;
        clearInterval(state.bargeIn.tick);
        state.bargeIn.ctx.close();
        state.bargeIn = null;
    }

    // ---------- Call mode (WhatsApp call overlay) ----------
    function setCallStatus(text) {
        const node = $('#call-status');
        if (node && state.callActive) node.textContent = text;
    }

    function startCall() {
        if (state.callActive) return;
        state.callActive = true;
        state.voiceLoop = true;
        state.muted = false;
        $('#call-overlay').hidden = false;
        $('#call-btn').classList.add('on');
        $('#call-mute').classList.remove('muted');
        $('#call-wave').replaceChildren();
        const started = Date.now();
        state.callTimer = setInterval(() => { $('#call-timer').textContent = fmtDuration((Date.now() - started) / 1000); }, 500);
        setCallStatus(t(state.run ? 'thinking' : 'listening'));
        if (!state.run) startRecording({ fromLoop: true });
    }

    function endCall() {
        state.callActive = false;
        state.voiceLoop = false;
        clearInterval(state.callTimer);
        stopBargeInMonitor();
        window.speechSynthesis && window.speechSynthesis.cancel();
        state.speaking = false;
        if (state.recorder) stopRecording(false);
        releaseMic();
        $('#call-overlay').hidden = true;
        $('#call-btn').classList.remove('on');
        $('#mic-btn').classList.remove('loop');
    }

    // ---------- Read replies aloud (speechSynthesis, like Ignite Chat) ----------
    function plainForSpeech(markdown) {
        return String(markdown || '')
            .replace(/```[\s\S]*?```/g, ` ${t('code_block')} `)
            .replace(/`([^`]+)`/g, '$1')
            .replace(/!?\[([^\]]*)\]\([^)]*\)/g, '$1')
            .replace(/https?:\/\/\S+/g, t('link'))
            .replace(/[*_#>|~]/g, '')
            .replace(/\s+/g, ' ')
            .trim();
    }

    function speak(text, onDone) {
        const clean = plainForSpeech(text);
        const finish = () => { state.speaking = false; stopBargeInMonitor(); if (onDone) onDone(); };
        if (!window.speechSynthesis || !(state.prefs.tts || state.callActive) || !clean) { finish(); return; }
        const lang = window.i18n.lang;
        const utterance = new SpeechSynthesisUtterance(clean);
        const voices = window.speechSynthesis.getVoices();
        utterance.voice = voices.find((v) => v.lang && v.lang.toLowerCase().startsWith(lang) && /natural|online/i.test(v.name))
            || voices.find((v) => v.lang && v.lang.toLowerCase().startsWith(lang)) || null;
        utterance.lang = utterance.voice ? utterance.voice.lang : (lang === 'es' ? 'es-MX' : 'en-US');
        utterance.onend = finish;
        utterance.onerror = finish;
        state.speaking = true;
        setCallStatus(t('speaking'));
        window.speechSynthesis.cancel();
        window.speechSynthesis.speak(utterance);
        setTimeout(startBargeInMonitor, 700);
    }

    function renderTtsButton() {
        const btn = $('#tts-btn');
        btn.classList.toggle('on', !!state.prefs.tts);
        btn.title = t(state.prefs.tts ? 'tts_on' : 'tts_off');
    }

    function renderTranscript(transcript) {
        clearMessages();
        for (const item of transcript || []) {
            if (item.role === 'user' && item.voice) appendVoiceBubble(null, item.voice_seconds || 0, voiceLoader(item.voice_id), { time: timeLabel(item.at), ticks: 'read' });
            else if (item.role === 'user') appendBubble('user', item.text, { time: timeLabel(item.at), ticks: 'read', attachments: item.attachments });
            else if (item.role === 'assistant') appendBubble('ai', item.text, { time: '' });
            else if (item.role === 'tool') appendStep({ name: item.name, risk: item.risk, input: item.input, status: item.status, output: item.output }, true);
        }
        if (!(transcript || []).length) renderEmptyTitle();
    }

    // ---------- Threads ----------
    function switchDraft(threadId) {
        const input = $('#input');
        if (state.threadId || threadId) {
            state.drafts.set(state.threadId, Object.assign(state.draft, {
                text: input.value, attachments: state.attachments, project: state.project,
            }));
        }
        state.threadId = threadId;
        state.draft = state.drafts.get(threadId) || { attachments: [] };
        state.drafts.delete(threadId);
        input.value = state.draft.text || '';
        state.attachments = state.draft.attachments;
        renderAttachments();
    }

    async function openThread(threadId) {
        if (state.starting || state.recorder || state.callActive) return;
        const navigation = ++state.navigation;
        state.loading = true;
        onInput();
        const data = await api('thread', threadId);
        if (navigation !== state.navigation) return;
        state.loading = false;
        onInput();
        if (data.error || data.id !== threadId) { toast(data.error || t('load_failed')); return; }
        switchDraft(threadId);
        delete state.prefs.unread[threadId];
        savePrefs();
        showView('chats');
        $('#chat-header').hidden = false;
        $('#chat-title-text').textContent = data.title || t('task');
        $('#chat-title-text').dataset.placeholder = '0';
        const activeRun = state.run?.threadId === threadId ? state.run : null;
        setHeaderAvatar(activeRun?.model || data.model);
        setProject(state.draft.project ?? data.project ?? '');
        renderTranscript(data.transcript);
        if (activeRun?.pending) appendApproval(activeRun.id, activeRun.pending);
        renderResumeButton();
        updateHeaderStatus();
        renderThreads();
    }

    function newTask() {
        if (state.starting || state.recorder || state.callActive) return;
        ++state.navigation;
        state.loading = false;
        switchDraft('');
        renderResumeButton();
        $('#chat-header').hidden = true;
        $('#chat-title-text').textContent = t('new_task');
        $('#chat-title-text').dataset.placeholder = '1';
        clearMessages();
        const empty = $('#empty-state');
        if (empty) empty.hidden = false;
        renderEmptyTitle();
        renderThreads();
        showView('chats');
        $('#input').focus();
    }

    function renderResumeButton() {
        const button = $('#resume-task');
        const run = state.run || state.interrupted;
        button.hidden = !run || (!!state.run && run.threadId === state.threadId);
        button.textContent = t(state.run ? 'return_to_task' : 'reconnect_task');
        button.title = run?.id || '';
    }

    function rememberRun(run) {
        try {
            if (run) localStorage.setItem(LAST_RUN_KEY, JSON.stringify({ id: run.id, threadId: run.threadId }));
            else localStorage.removeItem(LAST_RUN_KEY);
        } catch (error) {
            console.warn('[task] Cannot store recovery reference', error);
        }
    }

    async function resumeTask() {
        const run = state.run || state.interrupted;
        if (!run || state.starting || state.loading || state.recorder || state.callActive) return;
        if (run.threadId !== state.threadId) await openThread(run.threadId);
        if (state.run || state.interrupted !== run || run.threadId !== state.threadId) return;
        state.interrupted = null;
        state.run = run;
        run.retries = 0;
        run.reconnecting = false;
        run.voice = false;
        if (run.pending && !state.approvalNodes[run.pending.call_id]) appendApproval(run.id, run.pending);
        renderResumeButton();
        onInput();
        updateHeaderStatus();
        pollRun(run);
    }

    async function deleteCurrentThread() {
        if (!state.threadId || state.run || state.loading || state.starting || state.recorder || state.callActive) return;
        const id = state.threadId;
        if (state.interrupted?.threadId === id) { toast(t('unknown_outcome')); return; }
        if (!window.confirm(t('confirm_delete'))) return;
        state.starting = true;
        onInput();
        const result = await api('delete_thread', id);
        state.starting = false;
        onInput();
        if (result.error || !result.deleted) { toast(result.error || t('delete_failed')); return; }
        newTask();
        state.drafts.delete(id);
        refreshThreads();
    }

    function updateHeaderStatus() {
        const sub = $('#chat-sub');
        const running = state.run && state.run.threadId === state.threadId;
        sub.className = 'chat-sub' + (running ? (state.run.waiting ? ' waiting' : ' typing') : '');
        sub.textContent = running ? t(state.run.waiting ? 'waiting_approval' : 'typing') : (state.project ? baseName(state.project) : t('online'));
        if (state.offline || state.run?.reconnecting) sub.textContent = t('offline');
        else if (running && state.run.fallback && !state.run.waiting) {
            sub.textContent = t('using_fallback_model', { model: modelLabel(state.run.model) });
        }
        $('#cancel-run-btn').hidden = !running;
        const send = $('#send-btn');
        send.classList.toggle('stop', false);
    }

    // ---------- Runs ----------
    async function send(voiceText, voiceOpts) {
        const input = $('#input');
        const voice = typeof voiceText === 'string';
        const attachments = state.attachments.slice();
        const text = (voice ? voiceText.trim() : input.value.trim()) || (attachments.length ? t('attach_default_text') : '');
        if (!text || state.run || state.starting || state.loading) return;
        if (state.interrupted?.threadId === state.threadId) { toast(t('unknown_outcome')); return; }
        state.starting = true;
        const original = input.value;
        const draft = state.draft;
        window.speechSynthesis && window.speechSynthesis.cancel();
        if (!voice) input.value = '';
        state.attachments = [];
        renderAttachments();
        const userRow = voice && voiceOpts && voiceOpts.userRow ? voiceOpts.userRow : appendBubble('user', text, { ticks: 'sent', attachments });
        const payload = {
            thread_id: state.threadId, text, project: state.project, approve_for_me: $('#approve-for-me').checked, voice,
            model: (selectedModel() || {}).id || '',
            voice_id: (voiceOpts && voiceOpts.voiceId) || '',
            voice_seconds: Math.round(((voiceOpts && voiceOpts.seconds) || 0) * 10) / 10,
            attachments,
        };
        const signature = JSON.stringify(payload);
        if (draft.submission?.signature !== signature) {
            draft.submission = { signature, id: window.crypto.randomUUID().replaceAll('-', '') };
        }
        const result = await api('start_run', { ...payload, request_id: draft.submission.id });
        state.starting = false;
        if (result.error || !result.run_id || !result.thread_id) {
            if (!voice && !input.value) input.value = original;
            for (const item of state.attachments) {
                if (!attachments.some(a => a.path === item.path)) attachments.push(item);
            }
            state.attachments = attachments;
            userRow?.remove?.();
            renderAttachments();
            appendError(result.error || t('unknown_outcome'));
            return;
        }
        delete draft.submission;
        draft.attachments = state.attachments;
        setTicks(userRow, 'delivered');
        state.threadId = result.thread_id;
        state.run = { id: result.run_id, threadId: result.thread_id, after: 0, waiting: false, userRow, voice };
        onInput();
        rememberRun(state.run);
        renderResumeButton();
        state.phrases = thinkingPhrases(text);
        state.phraseIndex = 0;
        setHeaderAvatar((selectedModel() || {}).id);
        $('#chat-header').hidden = false;
        if ($('#chat-title-text').dataset.placeholder !== '0' || !state.threads.some((item) => item.id === result.thread_id)) {
            $('#chat-title-text').textContent = text.slice(0, 60);
            $('#chat-title-text').dataset.placeholder = '0';
        }
        showTyping();
        updateHeaderStatus();
        refreshThreads();
        pollRun(state.run);
    }

    async function pollRun(run) {
        let interrupted = false;
        while (state.run === run) {
            const result = await api('events', run.id, run.after);
            if (result.error) {
                if (result.offline && (run.retries || 0) < EVENT_RETRY_MS.length) {
                    run.reconnecting = true;
                    run.retries = (run.retries || 0) + 1;
                    updateHeaderStatus();
                    await api('ensure_engine');
                    await new Promise(resolve => setTimeout(resolve, EVENT_RETRY_MS[run.retries - 1]));
                    continue;
                }
                interrupted = true;
                if (result.status !== 404) state.interrupted = run;
                const message = result.error + ' · ' + t('unknown_outcome') + ' ' + run.id;
                if (run.threadId === state.threadId) appendError(message);
                else toast(message);
                break;
            }
            if (run.reconnecting) {
                run.reconnecting = false;
                run.retries = 0;
                updateHeaderStatus();
            }
            for (const event of result.events || []) {
                run.after = event.seq + 1;
                // Older engines can pause a chat for a second vote prompt. Saved proposals
                // belong in the pending list, even if the user has switched threads.
                if (event.type === 'approval_required' && event.data?.proposal_release) {
                    run.votePrompt = event.data.call_id;
                    continue;
                }
                if (event.type === 'approval_resolved' && run.votePrompt && event.data?.call_id === run.votePrompt) {
                    run.votePrompt = null;
                    continue;
                }
                if (event.type === 'status' && event.data?.model) {
                    run.model = event.data.model;
                    run.fallback = !!event.data.fallback;
                }
                if (event.type === 'approval_required') { run.pending = event.data; run.waiting = true; }
                if (event.type === 'approval_resolved') { run.pending = null; run.waiting = false; }
                if (run.threadId === state.threadId) handleEvent(run, event);
                else if (event.type === 'assistant_text') state.prefs.unread[run.threadId] = (state.prefs.unread[run.threadId] || 0) + 1;
            }
            if (run.votePrompt && result.state === 'waiting_approval') {
                // Stop only the waiting chat attempt. Never send a decision for the saved proposal.
                await api('cancel', run.id);
                state.stepNodes[run.votePrompt]?.remove();
                break;
            }
            if (['done', 'failed', 'cancelled'].includes(result.state)) {
                if (result.state === 'done') setTicks(run.userRow, 'read');
                if (result.state === 'cancelled') toast(t('stopped'));
                break;
            }
        }
        removeTyping();
        if (run.voice && !interrupted && run.threadId === state.threadId) {
            if (run.lastText) speak(run.lastText, resumeVoiceLoop);
            else setTimeout(resumeVoiceLoop, 300);
        }
        state.run = null;
        onInput();
        rememberRun(state.interrupted);
        renderResumeButton();
        state.phrases = [];
        state.toolPhrase = '';
        savePrefs();
        updateHeaderStatus();
        refreshThreads();
        refreshStatus();
    }

    function handleEvent(run, event) {
        const data = event.data || {};
        switch (event.type) {
            case 'status':
                if (data.model) {
                    setHeaderAvatar(run.model);
                    updateHeaderStatus();
                }
                break;
            case 'assistant_text': run.lastText = data.text; appendBubble('ai', data.text); showTyping(); break;
            case 'tool_call': {
                appendStep(data, false);
                const server = data.server || String(data.name || '').split('__')[0];
                state.toolPhrase = L('serverPhrases')[server] || t('using_server', { server });
                if (!data.needs_approval) showTyping(state.toolPhrase);
                break;
            }
            case 'approval_required': run.waiting = true; updateHeaderStatus(); appendApproval(run.id, data); break;
            case 'approval_resolved': {
                run.waiting = false;
                updateHeaderStatus();
                markApprovalResolved(state.approvalNodes[data.call_id], !!data.approved);
                showTyping();
                break;
            }
            case 'tool_result':
                state.toolPhrase = '';
                finishStep(state.stepNodes[data.call_id], data.status, data.output);
                showTyping();
                break;
            case 'error': appendError(data.text); break;
            case 'done': removeTyping(); break;
            default: break;
        }
    }

    // ---------- Composer ----------
    function onInput() {
        const input = $('#input');
        input.style.height = 'auto';
        input.style.height = Math.min(input.scrollHeight, 200) + 'px';
        $('#composer').classList.toggle('has-content', !!input.value.trim() || state.attachments.length > 0);
        if (input.value.trim() && !state.callActive) state.voiceLoop = false;
        const busy = !!state.run || state.starting || state.loading;
        $('#send-btn').disabled = busy;
        $('#mic-btn').disabled = busy;
        input.readOnly = state.starting;
        $('#attach-btn').disabled = state.starting;
    }

    // ---------- Views ----------
    function showView(name) {
        document.querySelectorAll('.view').forEach((view) => view.classList.toggle('active', view.id === `view-${name}`));
        document.querySelectorAll('.rail-btn[data-view]').forEach((btn) => btn.classList.toggle('active', btn.dataset.view === name));
        if (name === 'activity') renderActivity();
        if (name === 'connectors') renderConnectors();
        if (name === 'monitors') renderMonitors();
        if (name === 'settings') renderSettings();
    }

    async function renderActivity() {
        const box = $('#activity-list');
        const items = await api('activity');
        box.replaceChildren();
        if (!Array.isArray(items) || !items.length) {
            box.appendChild(el('div', 'card-sub', escapeHtml(t(Array.isArray(items) ? 'no_activity' : 'unavailable_activity'))));
            return;
        }
        state.prefs.lastActivitySeen = Math.max(...items.map((i) => i.id));
        savePrefs();
        $('#activity-badge').hidden = true;
        for (const item of items) {
            const node = el('div', 'activity-item');
            node.innerHTML = `
                <div class="activity-icon ${escapeHtml(item.kind)}">${item.kind === 'watcher' ? ICONS.eye : ICONS.bolt}</div>
                <div><div class="activity-title"></div><div class="activity-detail"></div></div>
                <div class="activity-meta">${escapeHtml(timeLabel(item.at))}<br>${item.emailed ? escapeHtml(t('emailed')) : ''}</div>`;
            node.querySelector('.activity-title').textContent = item.title;
            node.querySelector('.activity-detail').textContent = item.detail;
            node.addEventListener('click', () => node.classList.toggle('open'));
            box.appendChild(node);
        }
    }

    function renderConnectors() {
        const box = $('#connector-list');
        box.replaceChildren();
        if (state.offline) { box.textContent = t('offline'); return; }
        const servers = (state.status && state.status.servers) || [];
        if (!servers.length) box.appendChild(el('div', 'card-sub', escapeHtml(t('no_connectors'))));
        for (const server of servers) {
            const card = el('div', 'card');
            card.innerHTML = `
                <div class="card-head"><span class="step-icon">${ICONS[server.id] || ICONS.plug}</span>
                    <span class="card-title"></span><span class="status-dot ${server.connected ? 'ok' : 'bad'}"></span></div>
                <div class="card-sub"></div><div class="tool-tags"></div>`;
            card.querySelector('.card-title').textContent = server.title || server.id;
            card.querySelector('.card-sub').textContent = server.connected
                ? t('connector_tools', { transport: server.transport, count: server.tools.length }) : t('disconnected', { error: server.error || t('no_detail') });
            const tags = card.querySelector('.tool-tags');
            for (const tool of server.tools || []) {
                const tag = el('span', `tool-tag risk-${escapeHtml(tool.risk)}`);
                tag.textContent = tool.name;
                tag.title = `${tool.risk}: ${tool.description}`;
                tags.appendChild(tag);
            }
            box.appendChild(card);
        }
    }

    function meter(label, percent, hotAt) {
        const value = Math.round(percent || 0);
        return `<div class="card-sub">${escapeHtml(label)}: ${value}%</div><div class="meter ${value >= hotAt ? 'hot' : ''}"><i style="width:${value}%"></i></div>`;
    }

    function renderMonitors() {
        const box = $('#monitor-list');
        if (state.offline) { box.textContent = t('offline'); return; }
        box.replaceChildren();
        const status = state.status || {};
        const health = status.health || {};
        const watchers = status.watchers || {};
        const healthCard = el('div', 'card');
        let disks = '';
        for (const [mount, pct] of Object.entries(health.disks || {})) disks += meter(t('disk', { mount }), pct, 90);
        healthCard.innerHTML = `<div class="card-head"><span class="step-icon">${ICONS.system}</span><span class="card-title">${escapeHtml(t('health_title'))}</span></div>`
            + meter('CPU', health.cpu, 90) + meter('RAM', health.memory, 92) + disks;
        box.appendChild(healthCard);
        const labels = { ignite: [t('watch_ignite'), t('watch_ignite_sub')], folders: [t('watch_folders'), t('watch_folders_sub')], health: [t('watch_health'), t('watch_health_sub')] };
        for (const [key, info] of Object.entries(watchers)) {
            if (key.startsWith('mcp:')) labels[key] = [info.title || key.slice(4), info.description || t('watch_mcp_sub')];
        }
        for (const [key, [title, sub]] of Object.entries(labels)) {
            const info = watchers[key];
            const card = el('div', 'card');
            card.innerHTML = `<div class="card-head"><span class="step-icon">${ICONS.eye}</span><span class="card-title"></span><span class="status-dot ${info ? (info.ok ? 'ok' : 'bad') : ''}"></span></div><div class="card-sub"></div><div class="card-sub err"></div>`;
            card.querySelector('.card-title').textContent = title;
            card.querySelector('.card-sub').textContent = info ? t('last_check', { sub, time: timeLabel(info.last_run) }) : t('starting', { sub });
            card.querySelector('.err').textContent = info && info.error ? info.error : '';
            box.appendChild(card);
        }
    }

    // ---------- Language (installer choice by default, switchable here) ----------
    function refreshLanguage() {
        window.i18n.applyI18n();
        renderTtsButton();
        renderProjects();
        renderThreads();
        renderEmptyTitle();
        renderAttachments();
        renderSetup();
        updateHeaderStatus();
        if (state.status) {
            const tools = (state.status.servers || []).reduce((sum, s) => sum + (s.connected ? s.tools.length : 0), 0);
            $('#tools-chip').textContent = t('tools_count', { count: tools });
        }
        if ($('#chat-title-text').dataset.placeholder !== '0') $('#chat-title-text').textContent = t('new_task');
        if (document.querySelector('#view-settings.active')) renderSettings();
        if (document.querySelector('#view-monitors.active')) renderMonitors();
        if (document.querySelector('#view-connectors.active')) renderConnectors();
    }

    function syncLanguage(profile) {
        const language = profile && profile.language;
        if (language && window.i18n.setLang(language)) refreshLanguage();
    }

    function languageRow() {
        const row = el('div', 'form-row', `<span class="card-sub">${escapeHtml(t('language'))}</span><div class="lang-switch"></div>`);
        const box = row.querySelector('.lang-switch');
        for (const [code, label] of [['en', 'English'], ['es', 'Español']]) {
            const btn = el('button', 'lang-option' + (window.i18n.lang === code ? ' active' : ''));
            btn.textContent = label;
            btn.addEventListener('click', async () => {
                if (window.i18n.lang === code) return;
                const result = await api('set_language', code);
                if (result.error || !result.profile) { toast(t('language_failed')); return; }
                if (state.status) state.status.profile = result.profile;
                syncLanguage(result.profile);
                renderSettings();
                toast(t('language_saved'));
            });
            box.appendChild(btn);
        }
        return row;
    }

    function renderSettings() {
        const box = $('#settings-body');
        const profile = (state.status && state.status.profile) || {};
        box.replaceChildren();
        if (state.status && !state.status.email_configured) {
            box.appendChild(el('div', 'notice', t('notice_email')));
        }
        if (state.status && !state.status.memory_ready) {
            box.appendChild(el('div', 'notice', t('notice_memory')));
        }
        const rows = [
            [t('name'), escapeHtml(profile.name || '')],
            [t('notify_email'), escapeHtml(profile.email || '')],
            [t('model'), escapeHtml((state.status && state.status.model) || '')],
        ];
        for (const [label, value] of rows) box.appendChild(el('div', 'form-row', `<span class="card-sub">${escapeHtml(label)}</span><span>${value || '—'}</span>`));
        box.appendChild(languageRow());
        const photoRow = el('div', 'form-row', `<span class="card-sub">${escapeHtml(t('your_photo'))}</span><div class="photo-edit"><div class="photo-preview" id="photo-preview"></div><button class="btn ghost" id="photo-change">${escapeHtml(t('change_photo'))}</button><button class="btn ghost" id="photo-remove">${escapeHtml(t('remove'))}</button><input type="file" id="photo-input" accept="image/*" hidden></div>`);
        box.appendChild(photoRow);
        const preview = photoRow.querySelector('#photo-preview');
        const photo = localStorage.getItem(AVATAR_KEY) || '';
        if (photo.startsWith('data:image/')) {
            const img = el('img');
            img.src = photo;
            img.alt = t('your_photo');
            preview.appendChild(img);
        } else {
            preview.textContent = (profile.name || 'J').charAt(0).toUpperCase();
        }
        photoRow.querySelector('#photo-remove').hidden = !photo;
        photoRow.querySelector('#photo-change').addEventListener('click', () => photoRow.querySelector('#photo-input').click());
        photoRow.querySelector('#photo-input').addEventListener('change', async (ev) => {
            const file = ev.target.files && ev.target.files[0];
            if (!file) return;
            try {
                localStorage.setItem(AVATAR_KEY, await resizePhoto(file));
            } catch (err) {
                console.warn('[avatar] photo rejected', err);
                toast(t('bad_image'));
                return;
            }
            renderUserAvatar();
            renderSettings();
        });
        photoRow.querySelector('#photo-remove').addEventListener('click', () => {
            localStorage.removeItem(AVATAR_KEY);
            renderUserAvatar();
            renderSettings();
        });
        const accentRow = el('div', 'form-row', `<span class="card-sub">${escapeHtml(t('accent'))}</span><div class="swatches"></div>`);
        const swatches = accentRow.querySelector('.swatches');
        for (const color of ACCENTS) {
            const sw = el('button', 'swatch' + (color === state.prefs.accent ? ' active' : ''));
            sw.style.background = color;
            sw.setAttribute('aria-label', t('accent') + ' ' + color);
            sw.setAttribute('aria-pressed', String(color === state.prefs.accent));
            sw.addEventListener('click', () => { state.prefs.accent = color; savePrefs(); applyTheme(); renderSettings(); });
            swatches.appendChild(sw);
        }
        box.appendChild(accentRow);
        const stepsRow = el('div', 'form-row', `<span class="card-sub">${escapeHtml(t('tool_steps'))}</span>`);
        const stepsToggle = el('label', 'approve-toggle', `<input type="checkbox" ${state.prefs.showSteps ? 'checked' : ''}><span class="toggle-track"><span class="toggle-thumb"></span></span><span>${escapeHtml(t('show_in_chat'))}</span>`);
        stepsToggle.querySelector('input').addEventListener('change', (ev) => {
            state.prefs.showSteps = ev.target.checked;
            savePrefs();
            applyTheme();
        });
        stepsRow.appendChild(stepsToggle);
        box.appendChild(stepsRow);
        const history = el('label', 'approve-toggle');
        const toggle = el('input');
        toggle.type = 'checkbox';
        toggle.checked = !!state.prefs.hideHistory;
        toggle.addEventListener('change', () => {
            state.prefs.hideHistory = toggle.checked;
            savePrefs();
            applyTheme();
        });
        history.append(toggle, el('span', 'toggle-track', '<span class="toggle-thumb"></span>'),
            el('span', '', escapeHtml(t('hide_history'))));
        box.appendChild(history);
        box.appendChild(el('div', 'card-sub', t('settings_note')));
    }

    // ---------- Status ----------
    async function refreshStatus() {
        const status = await api('status');
        const dot = $('#engine-dot');
        state.offline = !!status.error;
        updateHeaderStatus();
        if (status.error) {
            $('#tools-chip').textContent = t('offline');
            if (document.querySelector('#view-connectors.active')) $('#connector-list').textContent = t('offline');
            if (document.querySelector('#view-monitors.active')) $('#monitor-list').textContent = t('offline');
            dot.className = 'engine-dot offline';
            dot.title = status.error;
            if (status.offline) api('ensure_engine');
            return;
        }
        state.status = status;
        syncLanguage(status.profile);
        dot.className = 'engine-dot online';
        dot.title = t('engine_online', { version: status.version });
        const tools = (status.servers || []).reduce((sum, s) => sum + (s.connected ? s.tools.length : 0), 0);
        $('#tools-chip').textContent = t('tools_count', { count: tools });
        renderModelPicker();
        renderUserAvatar();
        renderProjects();
        renderEmptyTitle();
        const activity = await api('activity');
        if (Array.isArray(activity) && activity.length) {
            const unseen = activity.filter((i) => i.id > (state.prefs.lastActivitySeen || 0)).length;
            const badge = $('#activity-badge');
            badge.hidden = !unseen || document.querySelector('#view-activity.active') != null;
            badge.textContent = unseen > 99 ? '99+' : String(unseen);
        }
        if (document.querySelector('#view-monitors.active')) renderMonitors();
        if (document.querySelector('#view-connectors.active')) renderConnectors();
    }

    // ---------- Wiring ----------
    function wire() {
        $('#input').addEventListener('input', onInput);
        $('#input').addEventListener('keydown', (ev) => {
            if (ev.key === 'Enter' && !ev.shiftKey) { ev.preventDefault(); send(); }
        });
        $('#send-btn').addEventListener('click', () => send());
        $('#mic-btn').addEventListener('click', () => (state.recorder ? stopRecording(true) : startRecording()));
        $('#rec-cancel').addEventListener('click', () => stopRecording(false));
        $('#rec-send').addEventListener('click', () => stopRecording(true));
        $('#call-btn').addEventListener('click', () => (state.callActive ? endCall() : startCall()));
        $('#call-end').addEventListener('click', endCall);
        $('#call-mute').addEventListener('click', () => {
            state.muted = !state.muted;
            $('#call-mute').classList.toggle('muted', state.muted);
            setCallStatus(t(state.muted ? 'mic_muted' : 'listening'));
        });
        $('#model-label').addEventListener('click', (ev) => { ev.stopPropagation(); $('#model-menu').hidden = !$('#model-menu').hidden; });
        document.addEventListener('click', (ev) => { if (!ev.target.closest('.model-picker')) $('#model-menu').hidden = true; });
        $('#tts-btn').addEventListener('click', () => {
            state.prefs.tts = !state.prefs.tts;
            if (!state.prefs.tts && window.speechSynthesis) window.speechSynthesis.cancel();
            savePrefs();
            renderTtsButton();
        });
        document.addEventListener('keydown', (ev) => {
            if (ev.key !== 'Escape') return;
            if (state.callActive) endCall();
            else if (state.recorder) stopRecording(false);
            else if (state.speaking && window.speechSynthesis) { state.voiceLoop = false; window.speechSynthesis.cancel(); }
        });
        $('#new-task-btn').addEventListener('click', newTask);
        $('#pending-reconciliations').addEventListener('click', showProposals);
        $('#thread-search').addEventListener('input', renderThreads);
        $('#cancel-run-btn').addEventListener('click', async () => {
            const run = state.run;
            if (!run || run.threadId !== state.threadId) return;
            const result = await api('cancel', run.id);
            if (state.run === run) toast(result.error || t('stopping'));
        });
        $('#delete-thread-btn').addEventListener('click', deleteCurrentThread);
        $('#resume-task').addEventListener('click', resumeTask);
        $('#theme-btn').addEventListener('click', () => { state.prefs.theme = state.prefs.theme === 'light' ? 'dark' : 'light'; savePrefs(); applyTheme(); });
        document.querySelectorAll('.rail-btn[data-view]').forEach((btn) => btn.addEventListener('click', () => showView(btn.dataset.view)));
        const addFolder = async () => {
            const path = await api('pick_folder');
            if (typeof path === 'string' && path) {
                if (!state.prefs.projects.includes(path)) state.prefs.projects.push(path);
                savePrefs();
                setProject(path);
            }
        };
        $('#add-project-btn').addEventListener('click', addFolder);
        $('#project-chip').addEventListener('click', addFolder);
        $('#approve-for-me').addEventListener('change', () => {
            $('#auto-warning').hidden = !$('#approve-for-me').checked;
        });
        $('#auto-warning').hidden = !$('#approve-for-me').checked;
        wireAttachments();
        wireSetup();
        document.addEventListener('click', (ev) => { if (ev.target && ev.target.id === 'empty-project') addFolder(); });
    }

    async function bootstrap() {
        applyTheme();
        wire();
        renderProjects();
        renderTtsButton();
        onInput();
        renderEmptyTitle();
        const last = window.safeJsonParse(localStorage.getItem(LAST_RUN_KEY), null);
        if (/^run_[a-f0-9]{20}$/.test(last?.id) && /^[a-zA-Z0-9_-]{6,64}$/.test(last?.threadId)) {
            state.interrupted = { id: last.id, threadId: last.threadId, after: 0 };
            renderResumeButton();
        }
        await refreshStatus();
        await refreshThreads();
        checkSetup(false);
        setInterval(refreshStatus, STATUS_POLL_MS);
        $('#input').focus();
    }

    applyTheme();
    if (window.pywebview && window.pywebview.api) bootstrap();
    else window.addEventListener('pywebviewready', bootstrap, { once: true });
})();
