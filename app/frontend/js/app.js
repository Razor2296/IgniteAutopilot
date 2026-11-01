/* Ignite Autopilot UI: Codex layout, WhatsApp UX.
 * All model/tool text goes through renderMarkdown() (DOMPurify) or escapeHtml(); messages are
 * appended node by node (never innerHTML += on a container).
 */
(function () {
    'use strict';

    const PREFS_KEY = 'autopilot.prefs';
    const STATUS_POLL_MS = 10000;
    const ACCENTS = ['#00a884', '#53bdeb', '#a78bfa', '#f472b6', '#f59e0b', '#ef4444'];
    const ICONS = {
        bolt: '<svg viewBox="0 0 24 24"><path d="M13 2 4 14h7l-1 8 9-12h-7z"/></svg>',
        folder: '<svg viewBox="0 0 24 24"><path d="M3 7a2 2 0 0 1 2-2h4l2 2h8a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z"/></svg>',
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
    // Ignite Chat-style dynamic thinking phrases; tool events replace them with what is really happening.
    const PHRASES_START = ['Leyendo tu pedido…', 'Entendiendo lo que necesitas…', 'Analizando la tarea…'];
    const PHRASES_MIDDLE = ['Planificando los pasos…', 'Reuniendo contexto…', 'Revisando opciones…'];
    const PHRASES_END = ['Preparando la respuesta…', 'Afinando detalles…', 'Casi listo…'];
    const PHRASES_BY_TOPIC = [
        [/c[oó]digo|proyecto|funci[oó]n|bug|test|python|script/i, ['Revisando el código…', 'Buscando en el proyecto…']],
        [/correo|gmail|email|bandeja|mail/i, ['Abriendo tu correo…', 'Leyendo tus mensajes…']],
        [/spotify|m[uú]sica|canci[oó]n|playlist|lista/i, ['Buscando música…', 'Revisando tus gustos…']],
        [/disco|ram|memoria|cpu|equipo|lento|proceso/i, ['Revisando tu equipo…', 'Midiendo recursos…']],
        [/carpeta|archivo|descargas|documentos|ordena|limpia/i, ['Explorando tus carpetas…', 'Revisando archivos…']],
        [/recuerda|record|anterior|antes|memoria/i, ['Buscando en tu memoria…']],
    ];
    const SERVER_PHRASES = {
        workspace: 'Trabajando en tus archivos…', system: 'Revisando tu equipo…', email: 'Consultando tu Gmail…',
        memory: 'Buscando en tu memoria…', spotify: 'Hablando con Spotify (si se abrió el navegador, autoriza tu cuenta)…',
    };
    const PHRASE_ROTATE_MS = 2400;
    const MAX_RECORD_MS = 5 * 60 * 1000;
    const VOICE_BARS = [6, 10, 16, 12, 22, 14, 8, 20, 18, 12, 24, 16, 10, 18, 14, 22, 8, 12, 16, 10, 6, 14, 20, 9, 13, 7];
    const SUGGESTIONS = [
        '¿Cómo está mi equipo? Revisa disco, RAM y procesos pesados',
        'Ordena mi carpeta Descargas por tipo de archivo',
        'Revisa mi bandeja de Gmail y resúmeme lo importante',
        'Busca TODOs en mi proyecto y propón cómo resolverlos',
    ];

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
        prefs: Object.assign({ theme: 'dark', accent: ACCENTS[0], projects: [], unread: {}, lastActivitySeen: 0, tts: true },
            window.safeJsonParse(localStorage.getItem(PREFS_KEY), {})),
        threads: [],
        threadId: '',
        project: '',
        status: null,
        run: null,
        stepNodes: {},
        approvalNodes: {},
        typingNode: null,
        lastRole: '',
        phrases: [],
        phraseIndex: 0,
        phraseTimer: null,
        recorder: null,
    };

    function thinkingPhrases(text) {
        const pick = (list) => list[Math.floor(Math.random() * list.length)];
        const topical = [];
        for (const [pattern, phrases] of PHRASES_BY_TOPIC) if (pattern.test(text || '')) topical.push(...phrases);
        return [...new Set([pick(PHRASES_START), ...topical.slice(0, 3), pick(PHRASES_MIDDLE), pick(PHRASES_END)])];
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
        if (date.toDateString() === yesterday.toDateString()) return 'Ayer';
        return date.toLocaleDateString([], { day: '2-digit', month: '2-digit', year: '2-digit' });
    }
    const nowTime = () => new Date().toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
    const baseName = (path) => String(path || '').replace(/[\\/]+$/, '').split(/[\\/]/).pop() || path;

    // ---------- Bridge ----------
    async function api(name, ...args) {
        if (!window.pywebview || !window.pywebview.api || typeof window.pywebview.api[name] !== 'function') {
            return { error: 'Puente de escritorio no disponible' };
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
        document.body.classList.toggle('light', state.prefs.theme === 'light');
        document.documentElement.style.setProperty('--accent', state.prefs.accent);
        document.documentElement.style.setProperty('--accent-soft', state.prefs.accent + '29');
    }

    // ---------- Sidebar ----------
    function renderProjects() {
        const list = $('#project-list');
        list.replaceChildren();
        const roots = (state.status && state.status.workspace_roots) || [];
        const all = [...new Set([...state.prefs.projects, ...roots])];
        const whole = el('li', 'project-item' + (state.project === '' ? ' active' : ''), ICONS.system + '<span>Todo el equipo</span>');
        whole.addEventListener('click', () => setProject(''));
        list.appendChild(whole);
        for (const path of all) {
            const item = el('li', 'project-item' + (state.project === path ? ' active' : ''), ICONS.folder + `<span>${escapeHtml(baseName(path))}</span>`);
            item.title = path;
            item.addEventListener('click', () => setProject(path));
            list.appendChild(item);
        }
    }

    function setProject(path) {
        state.project = path;
        $('#project-chip-text').textContent = path ? baseName(path) : 'Todo el equipo';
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
            const initial = thread.project ? escapeHtml(baseName(thread.project).charAt(0).toUpperCase()) : ICONS.bolt;
            const typing = thread.id === runningThread;
            row.innerHTML = `
                <div class="thread-avatar">${initial}</div>
                <div class="thread-main">
                    <div class="thread-title">${escapeHtml(thread.title || 'Nueva tarea')}</div>
                    <div class="thread-preview ${typing ? 'typing' : ''}">${typing ? 'trabajando…' : escapeHtml(thread.preview || '')}</div>
                </div>
                <div class="thread-meta ${unread ? 'has-unread' : ''}">
                    <span class="thread-time">${escapeHtml(timeLabel(thread.updated_at))}</span>
                    ${unread ? `<span class="unread">${unread}</span>` : ''}
                </div>`;
            row.addEventListener('click', () => openThread(thread.id));
            list.appendChild(row);
        }
    }

    async function refreshThreads() {
        const result = await api('threads');
        if (Array.isArray(result)) {
            state.threads = result;
            renderThreads();
        }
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
        node.innerHTML = `<div class="empty-logo">${ICONS.bolt}</div><h1 id="empty-title"></h1><div class="suggestions" id="suggestions"></div>`;
        return node;
    }

    function renderEmptyTitle() {
        const title = $('#empty-title');
        if (!title) return;
        const name = state.status && state.status.profile && state.status.profile.name;
        if (state.project) {
            title.innerHTML = `¿Qué hacemos en <u id="empty-project">${escapeHtml(baseName(state.project))}</u>?`;
        } else {
            title.textContent = name ? `¿Qué hacemos hoy, ${name}?` : '¿Qué hacemos hoy?';
        }
        const box = $('#suggestions');
        if (box && !box.childElementCount) {
            for (const text of SUGGESTIONS) {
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
                <span class="chip running">${done ? '' : 'en curso'}</span>
            </div>
            <div class="step-body">
                <div class="step-label">Entrada</div><pre class="step-in"></pre>
                <div class="step-label">Resultado</div><pre class="step-out">…</pre>
            </div>`;
        node.querySelector('.step-in').textContent = data.input || '';
        node.querySelector('.step-head').addEventListener('click', () => node.classList.toggle('open'));
        $('#messages').appendChild(node);
        if (data.call_id) state.stepNodes[data.call_id] = node;
        if (done) finishStep(node, data.status, data.output);
        state.lastRole = 'step';
        scrollBottom();
        return node;
    }

    function finishStep(node, status, output) {
        if (!node) return;
        const chip = node.querySelector('.chip');
        const labels = { ok: 'listo', error: 'error', denied: 'rechazado' };
        chip.className = `chip ${status}`;
        chip.textContent = labels[status] || status;
        node.querySelector('.step-out').textContent = output || '';
    }

    function appendApproval(runId, data) {
        removeTyping();
        const node = el('div', 'approval');
        node.innerHTML = `
            <div class="approval-title">${ICONS.shield}<span>Autopilot quiere ejecutar <code></code></span></div>
            <pre></pre>
            <div class="approval-actions">
                <button class="btn ghost" data-ok="0">Rechazar</button>
                <button class="btn primary" data-ok="1">Aprobar</button>
            </div>`;
        node.querySelector('code').textContent = String(data.name || '').replace('__', ' · ');
        node.querySelector('pre').textContent = data.input || '';
        node.querySelectorAll('button[data-ok]').forEach((btn) => btn.addEventListener('click', async () => {
            const approved = btn.dataset.ok === '1';
            node.classList.add('resolved');
            const result = await api('decide', runId, data.call_id, approved);
            if (result.error) { node.classList.remove('resolved'); toast(result.error); }
        }));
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

    function buildVoiceNote(audioUrl, durationSeconds) {
        const wrap = el('div', 'voice-note');
        wrap.innerHTML = `
            <button class="voice-play" title="Reproducir">${PLAY_ICON}</button>
            <div class="voice-wave">${VOICE_BARS.map((h) => `<i style="height:${h}px"></i>`).join('')}</div>
            <div class="voice-side"><span class="voice-mic">${MIC_ICON}</span><span class="voice-speed">1x</span></div>`;
        const bars = [...wrap.querySelectorAll('.voice-wave i')];
        const playBtn = wrap.querySelector('.voice-play');
        const speedBtn = wrap.querySelector('.voice-speed');
        const duration = el('div', 'voice-duration', escapeHtml(fmtDuration(durationSeconds)));
        if (!audioUrl) {
            playBtn.disabled = true;
            playBtn.style.opacity = '.4';
            return { node: wrap, duration };
        }
        const audio = new Audio(audioUrl);
        const paint = () => {
            const total = isFinite(audio.duration) && audio.duration > 0 ? audio.duration : durationSeconds || 1;
            const ratio = audio.currentTime / total;
            bars.forEach((bar, index) => bar.classList.toggle('played', index / bars.length < ratio));
            duration.textContent = fmtDuration(audio.paused && audio.currentTime === 0 ? total : audio.currentTime);
        };
        audio.addEventListener('timeupdate', paint);
        audio.addEventListener('ended', () => { playBtn.innerHTML = PLAY_ICON; audio.currentTime = 0; paint(); });
        playBtn.addEventListener('click', () => {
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

    function appendVoiceBubble(audioUrl, durationSeconds, transcript, opts = {}) {
        hideEmpty();
        removeTyping();
        const row = el('div', 'msg-row user' + (state.lastRole !== 'user' ? ' first' : ''));
        const bubble = el('div', 'bubble');
        const { node, duration } = buildVoiceNote(audioUrl, durationSeconds);
        bubble.appendChild(node);
        const caption = el('div', 'voice-transcript');
        caption.textContent = transcript == null ? 'Transcribiendo…' : transcript;
        bubble.appendChild(caption);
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
        row.captionNode = caption;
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

    async function startRecording() {
        if (state.recorder || state.run) return;
        let stream;
        try {
            stream = await navigator.mediaDevices.getUserMedia({ audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true } });
        } catch (err) {
            console.warn('[voice] microphone unavailable', err);
            toast('No pude usar el micrófono. Revisa los permisos de Windows.');
            return;
        }
        window.speechSynthesis && window.speechSynthesis.cancel();
        const mime = MediaRecorder.isTypeSupported('audio/webm;codecs=opus') ? 'audio/webm;codecs=opus' : 'audio/webm';
        const recorder = new MediaRecorder(stream, { mimeType: mime });
        const chunks = [];
        recorder.ondataavailable = (ev) => { if (ev.data && ev.data.size) chunks.push(ev.data); };
        const ctx = new AudioContext();
        const analyser = ctx.createAnalyser();
        analyser.fftSize = 256;
        ctx.createMediaStreamSource(stream).connect(analyser);
        const wave = $('#rec-wave');
        wave.replaceChildren();
        const levels = new Uint8Array(analyser.frequencyBinCount);
        const started = Date.now();
        const tick = setInterval(() => {
            analyser.getByteFrequencyData(levels);
            const level = levels.reduce((sum, v) => sum + v, 0) / levels.length;
            const bar = el('i');
            bar.style.height = `${Math.max(3, Math.min(28, level / 3))}px`;
            wave.appendChild(bar);
            while (wave.childElementCount > 90) wave.firstChild.remove();
            $('#rec-time').textContent = fmtDuration((Date.now() - started) / 1000);
            if (Date.now() - started > MAX_RECORD_MS) stopRecording(true);
        }, 100);
        state.recorder = { recorder, stream, ctx, chunks, tick, started, mime };
        recorder.start(250);
        $('#composer').classList.add('recording');
        $('#recording-bar').hidden = false;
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
        rec.stream.getTracks().forEach((track) => track.stop());
        rec.ctx.close();
        const seconds = (Date.now() - rec.started) / 1000;
        if (!sendIt || seconds < 0.6 || !rec.chunks.length) return;
        const blob = new Blob(rec.chunks, { type: rec.mime });
        const row = appendVoiceBubble(URL.createObjectURL(blob), seconds, null, { ticks: 'sent' });
        const result = await api('transcribe', await blobToBase64(blob), rec.mime);
        const text = (result && result.text || '').trim();
        if (result.error || !text) {
            row.captionNode.textContent = result.error || 'No se entendió el audio.';
            return;
        }
        row.captionNode.textContent = text;
        send(text, { voice: true, userRow: row });
    }

    // ---------- Read replies aloud (speechSynthesis, like Ignite Chat) ----------
    function plainForSpeech(markdown) {
        return String(markdown || '')
            .replace(/```[\s\S]*?```/g, ' (bloque de código) ')
            .replace(/`([^`]+)`/g, '$1')
            .replace(/!?\[([^\]]*)\]\([^)]*\)/g, '$1')
            .replace(/https?:\/\/\S+/g, 'enlace')
            .replace(/[*_#>|~]/g, '')
            .replace(/\s+/g, ' ')
            .trim();
    }

    function speak(text) {
        if (!window.speechSynthesis || !state.prefs.tts) return;
        const clean = plainForSpeech(text);
        if (!clean) return;
        const lang = (state.status && state.status.profile && state.status.profile.language) || 'es';
        const utterance = new SpeechSynthesisUtterance(clean);
        const voices = window.speechSynthesis.getVoices();
        utterance.voice = voices.find((v) => v.lang && v.lang.toLowerCase().startsWith(lang) && /natural|online/i.test(v.name))
            || voices.find((v) => v.lang && v.lang.toLowerCase().startsWith(lang)) || null;
        utterance.lang = utterance.voice ? utterance.voice.lang : (lang === 'es' ? 'es-MX' : 'en-US');
        window.speechSynthesis.speak(utterance);
    }

    function renderTtsButton() {
        const btn = $('#tts-btn');
        btn.classList.toggle('on', !!state.prefs.tts);
        btn.title = state.prefs.tts ? 'Leer en voz alta las respuestas a tus notas de voz (activado)' : 'Leer respuestas en voz alta (desactivado)';
    }

    function renderTranscript(transcript) {
        clearMessages();
        for (const item of transcript || []) {
            if (item.role === 'user' && item.voice) appendVoiceBubble(null, 0, item.text, { time: timeLabel(item.at), ticks: 'read' });
            else if (item.role === 'user') appendBubble('user', item.text, { time: timeLabel(item.at), ticks: 'read' });
            else if (item.role === 'assistant') appendBubble('ai', item.text, { time: '' });
            else if (item.role === 'tool') appendStep({ name: item.name, risk: item.risk, input: item.input, status: item.status, output: item.output }, true);
        }
        if (!(transcript || []).length) renderEmptyTitle();
    }

    // ---------- Threads ----------
    async function openThread(threadId) {
        state.threadId = threadId;
        delete state.prefs.unread[threadId];
        savePrefs();
        showView('chats');
        const data = await api('thread', threadId);
        if (data.error) { toast(data.error); return; }
        $('#chat-header').hidden = false;
        $('#chat-title-text').textContent = data.title || 'Tarea';
        setProject(data.project || '');
        renderTranscript(data.transcript);
        updateHeaderStatus();
        renderThreads();
    }

    function newTask() {
        state.threadId = '';
        $('#chat-header').hidden = true;
        clearMessages();
        const empty = $('#empty-state');
        if (empty) empty.hidden = false;
        renderEmptyTitle();
        renderThreads();
        showView('chats');
        $('#input').focus();
    }

    function updateHeaderStatus() {
        const sub = $('#chat-sub');
        const running = state.run && state.run.threadId === state.threadId;
        sub.className = 'chat-sub' + (running ? (state.run.waiting ? ' waiting' : ' typing') : '');
        sub.textContent = running ? (state.run.waiting ? 'esperando tu aprobación…' : 'escribiendo…') : (state.project ? baseName(state.project) : 'en línea');
        $('#cancel-run-btn').hidden = !running;
        const send = $('#send-btn');
        send.classList.toggle('stop', false);
    }

    // ---------- Runs ----------
    async function send(voiceText, voiceOpts) {
        const input = $('#input');
        const voice = typeof voiceText === 'string';
        const text = voice ? voiceText.trim() : input.value.trim();
        if (!text || state.run) return;
        window.speechSynthesis && window.speechSynthesis.cancel();
        if (!voice) {
            input.value = '';
            onInput();
        }
        const userRow = voice && voiceOpts && voiceOpts.userRow ? voiceOpts.userRow : appendBubble('user', text, { ticks: 'sent' });
        const result = await api('start_run', {
            thread_id: state.threadId, text, project: state.project, approve_for_me: $('#approve-for-me').checked, voice,
        });
        if (result.error) { appendError(result.error); return; }
        setTicks(userRow, 'delivered');
        state.threadId = result.thread_id;
        state.run = { id: result.run_id, threadId: result.thread_id, after: 0, waiting: false, userRow, voice };
        state.phrases = thinkingPhrases(text);
        state.phraseIndex = 0;
        $('#chat-header').hidden = false;
        if ($('#chat-title-text').textContent === 'Nueva tarea' || !state.threads.some((t) => t.id === result.thread_id)) {
            $('#chat-title-text').textContent = text.slice(0, 60);
        }
        showTyping();
        updateHeaderStatus();
        refreshThreads();
        pollRun(state.run);
    }

    async function pollRun(run) {
        while (state.run === run) {
            const result = await api('events', run.id, run.after);
            if (result.error) {
                if (result.offline) { await api('ensure_engine'); await new Promise((r) => setTimeout(r, 2000)); continue; }
                appendError(result.error);
                break;
            }
            for (const event of result.events || []) {
                run.after = event.seq + 1;
                if (run.threadId === state.threadId) handleEvent(run, event);
                else if (event.type === 'assistant_text') state.prefs.unread[run.threadId] = (state.prefs.unread[run.threadId] || 0) + 1;
            }
            if (['done', 'failed', 'cancelled'].includes(result.state)) break;
        }
        removeTyping();
        setTicks(run.userRow, 'read');
        if (run.voice && run.lastText && run.threadId === state.threadId) speak(run.lastText);
        state.run = null;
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
            case 'assistant_text': run.lastText = data.text; appendBubble('ai', data.text); showTyping(); break;
            case 'tool_call': {
                appendStep(data, false);
                const server = data.server || String(data.name || '').split('__')[0];
                state.toolPhrase = SERVER_PHRASES[server] || `Usando ${server}…`;
                if (!data.needs_approval) showTyping(state.toolPhrase);
                break;
            }
            case 'approval_required': run.waiting = true; updateHeaderStatus(); appendApproval(run.id, data); break;
            case 'approval_resolved': {
                run.waiting = false;
                updateHeaderStatus();
                const node = state.approvalNodes[data.call_id];
                if (node) node.classList.add('resolved');
                showTyping();
                break;
            }
            case 'tool_result': state.toolPhrase = ''; finishStep(state.stepNodes[data.call_id], data.status, data.output); showTyping(); break;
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
        $('#composer').classList.toggle('has-content', !!input.value.trim());
        $('#send-btn').disabled = !!state.run;
        $('#mic-btn').disabled = !!state.run;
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
        if (!Array.isArray(items) || !items.length) { box.appendChild(el('div', 'card-sub', 'Todavía no hay actividad.')); return; }
        state.prefs.lastActivitySeen = Math.max(...items.map((i) => i.id));
        savePrefs();
        $('#activity-badge').hidden = true;
        for (const item of items) {
            const node = el('div', 'activity-item');
            node.innerHTML = `
                <div class="activity-icon ${escapeHtml(item.kind)}">${item.kind === 'watcher' ? ICONS.eye : ICONS.bolt}</div>
                <div><div class="activity-title"></div><div class="activity-detail"></div></div>
                <div class="activity-meta">${escapeHtml(timeLabel(item.at))}<br>${item.emailed ? '✉ enviado' : ''}</div>`;
            node.querySelector('.activity-title').textContent = item.title;
            node.querySelector('.activity-detail').textContent = item.detail;
            node.addEventListener('click', () => node.classList.toggle('open'));
            box.appendChild(node);
        }
    }

    function renderConnectors() {
        const box = $('#connector-list');
        box.replaceChildren();
        const servers = (state.status && state.status.servers) || [];
        if (!servers.length) box.appendChild(el('div', 'card-sub', 'Sin conectores (¿motor apagado?).'));
        for (const server of servers) {
            const card = el('div', 'card');
            card.innerHTML = `
                <div class="card-head"><span class="step-icon">${ICONS[server.id] || ICONS.plug}</span>
                    <span class="card-title"></span><span class="status-dot ${server.connected ? 'ok' : 'bad'}"></span></div>
                <div class="card-sub"></div><div class="tool-tags"></div>`;
            card.querySelector('.card-title').textContent = server.title || server.id;
            card.querySelector('.card-sub').textContent = server.connected
                ? `${server.transport} · ${server.tools.length} herramientas` : `Desconectado: ${server.error || 'sin detalle'}`;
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
        box.replaceChildren();
        const status = state.status || {};
        const health = status.health || {};
        const watchers = status.watchers || {};
        const healthCard = el('div', 'card');
        let disks = '';
        for (const [mount, pct] of Object.entries(health.disks || {})) disks += meter(`Disco ${mount}`, pct, 90);
        healthCard.innerHTML = `<div class="card-head"><span class="step-icon">${ICONS.system}</span><span class="card-title">Salud del equipo</span></div>`
            + meter('CPU', health.cpu, 90) + meter('RAM', health.memory, 92) + disks;
        box.appendChild(healthCard);
        const labels = { ignite: ['Ignite API', 'Cada archivo procesado por Ignite API te llega por correo.'], folders: ['Carpetas', 'Archivos nuevos o modificados.'], health: ['Alertas de salud', 'Disco lleno o RAM al límite.'] };
        for (const [key, [title, sub]] of Object.entries(labels)) {
            const info = watchers[key];
            const card = el('div', 'card');
            card.innerHTML = `<div class="card-head"><span class="step-icon">${ICONS.eye}</span><span class="card-title"></span><span class="status-dot ${info ? (info.ok ? 'ok' : 'bad') : ''}"></span></div><div class="card-sub"></div><div class="card-sub err"></div>`;
            card.querySelector('.card-title').textContent = title;
            card.querySelector('.card-sub').textContent = info ? `${sub} Última revisión ${timeLabel(info.last_run)}.` : `${sub} Iniciando…`;
            card.querySelector('.err').textContent = info && info.error ? info.error : '';
            box.appendChild(card);
        }
    }

    function renderSettings() {
        const box = $('#settings-body');
        const profile = (state.status && state.status.profile) || {};
        box.replaceChildren();
        if (state.status && !state.status.email_configured) {
            box.appendChild(el('div', 'notice', 'Para que Autopilot te escriba y lea tu Gmail, crea una <b>contraseña de aplicación</b> en tu cuenta de Google y guárdala en Key Vault <code>kvigniteautopilot</code> como <code>AUTOPILOT-SMTP-PASSWORD</code>.'));
        }
        if (state.status && !state.status.memory_ready) {
            box.appendChild(el('div', 'notice', 'La memoria en Neon aún no está lista (revisa <code>AUTOPILOT-DATABASE-URL</code>).'));
        }
        const rows = [
            ['Nombre', escapeHtml(profile.name || '')],
            ['Correo de avisos', escapeHtml(profile.email || '')],
            ['Idioma', escapeHtml(profile.language || '')],
            ['Modelo', escapeHtml((state.status && state.status.model) || '')],
        ];
        for (const [label, value] of rows) box.appendChild(el('div', 'form-row', `<span class="card-sub">${label}</span><span>${value || '—'}</span>`));
        const accentRow = el('div', 'form-row', '<span class="card-sub">Color de acento</span><div class="swatches"></div>');
        const swatches = accentRow.querySelector('.swatches');
        for (const color of ACCENTS) {
            const sw = el('button', 'swatch' + (color === state.prefs.accent ? ' active' : ''));
            sw.style.background = color;
            sw.addEventListener('click', () => { state.prefs.accent = color; savePrefs(); applyTheme(); renderSettings(); });
            swatches.appendChild(sw);
        }
        box.appendChild(accentRow);
        box.appendChild(el('div', 'card-sub', 'Nombre, correo e idioma se cambian en <code>%LOCALAPPDATA%\\IgniteAutopilot\\.env</code> (AUTOPILOT_USER_NAME, AUTOPILOT_USER_EMAIL, AUTOPILOT_LANGUAGE).'));
    }

    // ---------- Status ----------
    async function refreshStatus() {
        const status = await api('status');
        const dot = $('#engine-dot');
        if (status.error) {
            dot.className = 'engine-dot offline';
            dot.title = status.error;
            if (status.offline) api('ensure_engine');
            return;
        }
        state.status = status;
        dot.className = 'engine-dot online';
        dot.title = `Motor ${status.version} en línea`;
        const tools = (status.servers || []).reduce((sum, s) => sum + (s.connected ? s.tools.length : 0), 0);
        $('#tools-chip').textContent = `${tools} herramientas`;
        $('#model-label').textContent = String(status.model || 'Claude').replace(/^claude-/, 'Claude ').replace(/-(\d+)-(\d+)$/, ' $1.$2').replace(/-/g, ' ');
        const name = status.profile && status.profile.name;
        if (name) $('#rail-avatar').textContent = name.charAt(0).toUpperCase();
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
    }

    // ---------- Wiring ----------
    function wire() {
        $('#input').addEventListener('input', onInput);
        $('#input').addEventListener('keydown', (ev) => {
            if (ev.key === 'Enter' && !ev.shiftKey) { ev.preventDefault(); send(); }
        });
        $('#send-btn').addEventListener('click', () => send());
        $('#mic-btn').addEventListener('click', startRecording);
        $('#rec-cancel').addEventListener('click', () => stopRecording(false));
        $('#rec-send').addEventListener('click', () => stopRecording(true));
        $('#tts-btn').addEventListener('click', () => {
            state.prefs.tts = !state.prefs.tts;
            if (!state.prefs.tts && window.speechSynthesis) window.speechSynthesis.cancel();
            savePrefs();
            renderTtsButton();
        });
        document.addEventListener('keydown', (ev) => { if (ev.key === 'Escape' && state.recorder) stopRecording(false); });
        $('#new-task-btn').addEventListener('click', newTask);
        $('#thread-search').addEventListener('input', renderThreads);
        $('#cancel-run-btn').addEventListener('click', () => { if (state.run) api('cancel', state.run.id); });
        $('#delete-thread-btn').addEventListener('click', async () => {
            if (!state.threadId || state.run) return;
            await api('delete_thread', state.threadId);
            newTask();
            refreshThreads();
        });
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
        $('#attach-btn').addEventListener('click', async () => {
            const path = await api('pick_folder');
            if (typeof path === 'string' && path) {
                const input = $('#input');
                input.value = `${input.value}${input.value ? ' ' : ''}\`${path}\``;
                onInput();
                input.focus();
            }
        });
        document.addEventListener('click', (ev) => { if (ev.target && ev.target.id === 'empty-project') addFolder(); });
    }

    async function bootstrap() {
        applyTheme();
        wire();
        renderTtsButton();
        onInput();
        renderEmptyTitle();
        await refreshStatus();
        await refreshThreads();
        setInterval(refreshStatus, STATUS_POLL_MS);
        $('#input').focus();
    }

    applyTheme();
    if (window.pywebview && window.pywebview.api) bootstrap();
    else window.addEventListener('pywebviewready', bootstrap, { once: true });
})();
