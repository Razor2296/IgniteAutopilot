// Run the desktop controller with isolated DOM nodes and a manually scheduled bridge.
const assert = require('node:assert/strict');
const { readFileSync } = require('node:fs');
const { join } = require('node:path');
const { test } = require('node:test');
const vm = require('node:vm');

function desktop() {
    const nodes = new Map();
    const calls = [];
    const notices = [];
    const noop = () => {};
    const dom = (key) => {
        if (!nodes.has(key)) nodes.set(key, {
            dataset: {}, style: {}, classList: { toggle: noop },
            focus: noop, value: '', checked: false, hidden: false,
        });
        return nodes.get(key);
    };
    const context = {
        window: { crypto: require('node:crypto'), safeJsonParse: (_, fallback) => fallback, i18n: { t: key => key } },
        localStorage: { getItem: noop, setItem: noop, removeItem: noop },
        document: { querySelector: dom }, noop, setTimeout: resolve => resolve(),
        bridge: (method, ...args) => new Promise(resolve => calls.push({ method, args, resolve })),
        notice: value => notices.push(value),
    };
    const source = readFileSync(join(__dirname, '../../../frontend/js/app.js'), 'utf8');
    // Replace only startup and rendering in the isolated test copy.
    const end = source.lastIndexOf('    applyTheme();');
    assert.ok(end > 0);
    vm.runInNewContext(source.slice(0, end) + `
        api = bridge;
        showView = renderProjects = renderThreads = renderAttachments = renderEmptyTitle = noop;
        updateHeaderStatus = setHeaderAvatar = clearMessages = removeTyping = showTyping = noop;
        refreshThreads = refreshStatus = thinkingPhrases = noop;
        appendBubble = () => ({ remove: noop });
        toast = appendError = notice;
        renderTranscript = rows => { state.rendered = rows; };
        appendApproval = (id, data) => notice([id, data.call_id].join('/'));
        window.test = { state, newTask, openThread, send, attachFrom, pollRun, resumeTask, deleteCurrentThread, window };
    })();`, context);
    const { state, openThread } = context.window.test;
    async function visit(id) {
        const load = openThread(id);
        calls.at(-1).resolve({ id, project: id, transcript: id });
        await load;
    }
    return { ...context.window.test, calls, notices, visit, input: dom('#input'), dom, state };
}

test('late or failed loads cannot change the selected task, project or transcript', async () => {
    const ui = desktop();
    const first = ui.openThread('A');
    await ui.visit('B');
    ui.calls[0].resolve({ id: 'A', project: 'A', transcript: 'A' });
    await first;
    const failed = ui.openThread('C');
    ui.input.value = 'B only';
    await ui.send();
    assert.equal(ui.calls.length, 3);
    ui.calls.at(-1).resolve({ error: 'offline' });
    await failed;
    assert.deepEqual([ui.state.threadId, ui.state.project, ui.state.rendered], ['B', 'B', 'B']);
    const late = ui.openThread('A');
    ui.newTask();
    ui.calls.at(-1).resolve({ id: 'A', project: 'A' });
    await late;
    assert.equal(ui.state.threadId, '');
});

test('a delayed attachment stays with its draft and a failed start restores it exactly once', async () => {
    const ui = desktop();
    await ui.visit('A');
    ui.input.value = 'draft A';
    let finish;
    const attaching = ui.attachFrom(new Promise(resolve => { finish = resolve; }));
    ui.newTask();
    finish({ attachment: { path: 'one.txt' } });
    await attaching;
    assert.equal(ui.input.value, '');
    assert.equal(ui.state.attachments.length, 0);
    await ui.visit('A');
    assert.equal(ui.input.value, 'draft A');
    const start = ui.send();
    ui.input.value = 'second';
    await ui.send();
    assert.equal(ui.calls.filter(call => call.method === 'start_run').length, 1);
    assert.equal(ui.calls.at(-1).args[0].attachments[0].path, 'one.txt');
    ui.input.value = '';
    ui.calls.at(-1).resolve({ error: 'offline' });
    await start;
    assert.equal(ui.input.value, 'draft A');
    assert.equal(ui.state.attachments.length, 1);
    assert.equal(ui.state.starting, false);
    assert.equal(ui.input.readOnly, false);
    const requestId = ui.calls.at(-1).args[0].request_id;
    const retry = ui.send();
    assert.equal(ui.calls.at(-1).args[0].request_id, requestId);
    ui.calls.at(-1).resolve({ error: 'offline' });
    await retry;
});

test('returning to a waiting task restores the live prompt without making a decision', async () => {
    const ui = desktop();
    await ui.visit('B');
    const run = ui.state.run = { id: 'run1', threadId: 'A', after: 0 };
    const polling = ui.pollRun(run);
    ui.calls.at(-1).resolve({ state: 'waiting_approval', events: [
        { seq: 0, type: 'approval_required', data: { call_id: 'action' } },
    ] });
    await new Promise(resolve => setImmediate(resolve));
    const pending = ui.calls.at(-1);
    await ui.visit('A');
    assert.deepEqual(ui.notices, ['run1/action']);
    assert.equal(pending.args[1], 1);
    pending.resolve({ state: 'cancelled', events: [] });
    await polling;
    assert.equal(ui.state.run, null);
    assert.equal(ui.calls.some(call => call.method === 'decide'), false);
});


test('recovery continues from the last event without sending the task a second time', async () => {
    const ui = desktop();
    await ui.visit('A');
    const run = ui.state.run = { id: 'run1', threadId: 'A', after: 5 };
    const polling = ui.pollRun(run);
    const tick = () => new Promise(resolve => setImmediate(resolve));
    for (let attempt = 0; attempt < 4; attempt++) {
        assert.equal(ui.calls.at(-1).method, 'events');
        ui.calls.at(-1).resolve({ offline: true, error: 'offline' });
        await tick();
        if (attempt < 3) {
            assert.equal(ui.calls.at(-1).method, 'ensure_engine');
            ui.calls.at(-1).resolve({});
            await tick();
        }
    }
    await polling;
    assert.equal(ui.state.interrupted, run);
    assert.equal(ui.dom('#resume-task').hidden, false);
    ui.input.value = 'unrelated draft';
    await ui.send();
    await ui.resumeTask();
    assert.equal(ui.calls.at(-1).method, 'events');
    assert.deepEqual(ui.calls.at(-1).args, ['run1', 5]);
    ui.calls.at(-1).resolve({ state: 'done', events: [] });
    await tick();
    assert.equal(ui.state.run, null);
    assert.equal(ui.state.interrupted, null);
    assert.equal(ui.calls.some(call => call.method === 'start_run'), false);
    assert.equal(ui.input.value, 'unrelated draft');
});

test('delete requires confirmation and successful deletion before leaving the current task', async () => {
    const ui = desktop();
    await ui.visit('A');
    ui.input.value = 'keep this';
    ui.window.confirm = () => false;
    await ui.deleteCurrentThread();
    assert.equal(ui.calls.length, 1);
    ui.window.confirm = () => true;
    const failed = ui.deleteCurrentThread();
    assert.equal(ui.calls.at(-1).method, 'delete_thread');
    ui.calls.at(-1).resolve({ error: 'locked' });
    await failed;
    assert.equal(ui.state.threadId, 'A');
    assert.equal(ui.input.value, 'keep this');
    const success = ui.deleteCurrentThread();
    ui.calls.at(-1).resolve({ deleted: true });
    await success;
    assert.equal(ui.state.threadId, '');
    assert.equal(ui.state.drafts.has('A'), false);
});
