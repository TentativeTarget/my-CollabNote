/*
 * P3-11 模組自檢（Node，無需啟動 Electron 或後端）
 *
 *   node tests/p3-11-selftest.js
 *
 * 覆蓋：api 請求層（demo 分支、重試、header）、events 事件流生命週期
 * （單一實例、重連補拉、舊回呼隔離、stop 後不再收事件、不做內容去重）、notes 儲存／同步
 * （防抖、keepalive 保存、pendingRemote、合併、單飛、reset 世代防護），
 * 以及 index.html / package.json 的接線與打包清單靜態檢查。
 */
'use strict';

const assert = require('assert');
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const apiModule = require('../frontend/js/api.js');
const eventsModule = require('../frontend/js/events.js');
const notesModule = require('../frontend/js/notes.js');

const ROOT = path.resolve(__dirname, '..');
const sleep = ms => new Promise(resolve => setTimeout(resolve, ms));

let passed = 0;
const failures = [];
async function test(name, fn) {
    try {
        await fn();
        passed += 1;
        console.log(`  ok  ${name}`);
    } catch (error) {
        failures.push(name);
        console.error(`FAIL  ${name}`);
        console.error(error && error.stack ? error.stack : error);
    }
}

function jsonResponse(body, options = {}) {
    return {
        ok: options.ok !== false,
        status: options.status || (options.ok === false ? 400 : 200),
        json: async () => body
    };
}

async function quietErrors(fn) {
    const original = console.error;
    console.error = () => {};
    try {
        return await fn();
    } finally {
        console.error = original;
    }
}

// ────────────────────────────── api.js ──────────────────────────────

async function testApi() {
    console.log('\n[api.js]');
    await test('normalizeServerUrl：补协议、去尾斜线、拒绝非 http(s)', () => {
        assert.equal(apiModule.normalizeServerUrl(''), '');
        assert.equal(apiModule.normalizeServerUrl('192.168.1.8:8765'), 'http://192.168.1.8:8765');
        assert.equal(apiModule.normalizeServerUrl('http://example.test:8765/'), 'http://example.test:8765');
        assert.equal(apiModule.normalizeServerUrl('https://example.test/base/'), 'https://example.test/base');
        assert.equal(apiModule.normalizeServerUrl('ftp://example.test'), '');
        assert.equal(apiModule.normalizeServerUrl('http://'), '');
    });

    await test('请求注入地址、Content-Type、Bearer token，并返回 JSON', async () => {
        const calls = [];
        const client = apiModule.createApiClient({
            getBaseUrl: () => 'http://srv:8765',
            getToken: () => 'tok-1',
            fetchImpl: async (url, init) => {
                calls.push({ url, init });
                return jsonResponse({ ok: 1 });
            }
        });
        const result = await client.request('/api/notes', { method: 'POST', body: '{"a":1}' });
        assert.deepEqual(result, { ok: 1 });
        assert.equal(calls.length, 1);
        assert.equal(calls[0].url, 'http://srv:8765/api/notes');
        assert.equal(calls[0].init.method, 'POST');
        assert.equal(calls[0].init.headers['Content-Type'], 'application/json');
        assert.equal(calls[0].init.headers.Authorization, 'Bearer tok-1');
    });

    await test('没有 token 时不发送 Authorization；请求头可覆盖默认值', async () => {
        const calls = [];
        const client = apiModule.createApiClient({
            getBaseUrl: () => 'http://srv',
            getToken: () => null,
            fetchImpl: async (url, init) => { calls.push(init); return jsonResponse([]); }
        });
        await client.request('/api/notes', { headers: { 'X-Test': '1' } });
        assert.equal(calls[0].headers.Authorization, undefined);
        assert.equal(calls[0].headers['X-Test'], '1');
    });

    await test('HTTP 错误不重试，保留 status 并抛错', async () => {
        let calls = 0;
        const client = apiModule.createApiClient({
            getBaseUrl: () => 'http://srv',
            getToken: () => 't',
            attempts: 4,
            retryDelayMs: 1,
            fetchImpl: async () => { calls += 1; return jsonResponse({}, { ok: false, status: 400 }); }
        });
        let caught = null;
        try { await client.request('/api/x'); } catch (error) { caught = error; }
        assert.ok(caught);
        assert.equal(caught.status, 400);
        assert.equal(calls, 1);
    });

    await test('网络错误重试到耗尽：逐次通知网络错误，最后通知连接失败', async () => {
        let calls = 0;
        let networkErrors = 0;
        let connectionErrors = 0;
        const client = apiModule.createApiClient({
            getBaseUrl: () => 'http://srv',
            getToken: () => 't',
            attempts: 3,
            retryDelayMs: 1,
            fetchImpl: async () => { calls += 1; throw new TypeError('fetch failed'); },
            onNetworkError: () => { networkErrors += 1; },
            onConnectionError: () => { connectionErrors += 1; }
        });
        let caught = null;
        try { await client.request('/api/x'); } catch (error) { caught = error; }
        assert.ok(caught);
        assert.equal(calls, 3);
        assert.equal(networkErrors, 3);
        assert.equal(connectionErrors, 1);
    });

    await test('网络错误后恢复：重试成功则不报连接失败', async () => {
        let calls = 0;
        let networkErrors = 0;
        let connectionErrors = 0;
        const client = apiModule.createApiClient({
            getBaseUrl: () => 'http://srv',
            getToken: () => 't',
            attempts: 4,
            retryDelayMs: 1,
            fetchImpl: async () => {
                calls += 1;
                if (calls === 1) throw new TypeError('fetch failed');
                return jsonResponse({ recovered: true });
            },
            onNetworkError: () => { networkErrors += 1; },
            onConnectionError: () => { connectionErrors += 1; }
        });
        assert.deepEqual(await client.request('/api/x'), { recovered: true });
        assert.equal(calls, 2);
        assert.equal(networkErrors, 1);
        assert.equal(connectionErrors, 0);
    });

    await test('演示模式短路：走 demoRequest，不调用 fetch', async () => {
        const demoCalls = [];
        let fetchCalled = false;
        const client = apiModule.createApiClient({
            getBaseUrl: () => 'http://srv',
            getToken: () => 't',
            isDemoEnabled: () => true,
            demoRequest: async (p, o) => { demoCalls.push({ p, o }); return { demo: true }; },
            fetchImpl: async () => { fetchCalled = true; return jsonResponse({}); }
        });
        const out = await client.request('/api/notes/1', { method: 'PUT', body: '{}' });
        assert.deepEqual(out, { demo: true });
        assert.equal(demoCalls.length, 1);
        assert.equal(demoCalls[0].p, '/api/notes/1');
        assert.equal(fetchCalled, false);
    });
}

// ────────────────────────────── events.js ──────────────────────────────

class FakeEventSource {
    constructor(url) {
        this.url = url;
        this.listeners = new Map();
        this.closed = false;
        FakeEventSource.instances.push(this);
    }
    addEventListener(type, handler) {
        if (!this.listeners.has(type)) this.listeners.set(type, []);
        this.listeners.get(type).push(handler);
    }
    emit(type, payload) {
        for (const handler of this.listeners.get(type) || []) handler(payload);
    }
    emitData(data) {
        this.emit('message', { data: typeof data === 'string' ? data : JSON.stringify(data) });
    }
    close() { this.closed = true; }
}
FakeEventSource.instances = [];

function makeStream(extra = {}) {
    const received = [];
    const reconnects = [];
    const errors = [];
    const stream = eventsModule.createRealtimeStream({
        getUrl: () => 'http://srv/api/events?token=tok',
        EventSourceImpl: FakeEventSource,
        onEvent: event => received.push(event),
        onReconnect: () => reconnects.push(true),
        onError: error => errors.push(error),
        ...extra
    });
    return { stream, received, reconnects, errors };
}

async function testEvents() {
    console.log('\n[events.js]');
    await test('start 只建一条连接；首次 open 不触发重连补偿；JSON 事件解析后回调', () => {
        FakeEventSource.instances = [];
        const h = makeStream();
        assert.equal(h.stream.start(), true);
        assert.equal(FakeEventSource.instances.length, 1);
        const source = FakeEventSource.instances[0];
        assert.equal(source.url, 'http://srv/api/events?token=tok');
        source.emit('open');
        assert.equal(h.reconnects.length, 0);
        source.emitData({ type: 'note-updated', note: { id: 1, content: 'v1' } });
        assert.equal(h.received.length, 1);
        assert.equal(h.received[0].type, 'note-updated');
        source.emitData('not json');
        source.emitData({ noType: true });
        assert.equal(h.received.length, 1);
        source.emitData({ type: 'presence', noteId: 1, people: [] });
        assert.equal(h.received.length, 2);
    });

    await test('断线重连：同一实例再次 open 只触发一次补偿；相同内容事件照常逐条交付（不做内容级去重）', () => {
        FakeEventSource.instances = [];
        const h = makeStream();
        h.stream.start();
        const source = FakeEventSource.instances[0];
        source.emit('open');
        const event = { type: 'note-updated', note: { id: 7, title: 'T', content: 'same' } };
        source.emitData(event);
        assert.equal(h.received.length, 1);

        source.emit('error', new Error('connection lost'));
        source.emit('open');
        assert.equal(h.reconnects.length, 1);

        // 后端没有事件 id，无法区分「重播」与合法的相同内容；相同内容也必须交付，
        // 由幂等的事件处理（整表合并 / 套用相同内容 / 刷新賬本）保证结果一致。
        source.emitData(event);
        assert.equal(h.received.length, 2);

        source.emitData({ type: 'note-updated', note: { id: 7, title: 'T', content: 'new' } });
        assert.equal(h.received.length, 3);
        assert.equal(h.stream.getStats().reconnects, 1);
    });

    await test('A→B→A 的合法更新与连续相同的 ledger-changed 都必须逐条交付（不做内容去重）', () => {
        FakeEventSource.instances = [];
        const h = makeStream();
        h.stream.start();
        const source = FakeEventSource.instances[0];
        source.emit('open');
        source.emitData({ type: 'note-updated', note: { id: 1, content: 'A' } });
        source.emitData({ type: 'note-updated', note: { id: 1, content: 'B' } });
        source.emitData({ type: 'note-updated', note: { id: 1, content: 'A' } });
        assert.equal(h.received.length, 3);
        assert.deepEqual(h.received.map(item => item.note.content), ['A', 'B', 'A']);

        const ledgerEvent = { type: 'ledger-changed', ledgerId: 2, sid: 'other' };
        source.emitData(ledgerEvent);
        source.emitData(ledgerEvent);
        source.emitData(ledgerEvent);
        assert.equal(h.received.length, 6);
        assert.equal(h.received.filter(item => item.type === 'ledger-changed').length, 3);
    });

    await test('旧实例的 open / error 回调同样被隔离：不会触发重连补偿或错误回调', () => {
        FakeEventSource.instances = [];
        const h = makeStream();
        h.stream.start();
        const first = FakeEventSource.instances[0];
        first.emit('open');
        h.stream.start(); // 换新实例
        const second = FakeEventSource.instances[1];
        second.emit('open');
        assert.equal(h.reconnects.length, 0);

        first.emit('open');
        first.emit('error', new Error('stale'));
        assert.equal(h.reconnects.length, 0);
        assert.equal(h.errors.length, 0);

        second.emit('error', new Error('current'));
        assert.equal(h.errors.length, 1);
        assert.equal(h.errors[0].message, 'current');
    });

    await test('重复 start 会关闭旧连接；旧连接残留事件不会进入回调（单实例，不重复订阅）', () => {
        FakeEventSource.instances = [];
        const h = makeStream();
        h.stream.start();
        const first = FakeEventSource.instances[0];
        first.emit('open');
        first.emitData({ type: 'note-created', note: { id: 1 } });
        assert.equal(h.received.length, 1);

        h.stream.start();
        assert.equal(first.closed, true);
        const second = FakeEventSource.instances[1];
        assert.notEqual(first, second);
        // 旧实例上残留的回调（即使浏览器还没清掉）被忽略
        first.emitData({ type: 'note-created', note: { id: 2 } });
        assert.equal(h.received.length, 1);
        assert.equal(h.stream.getStats().reconnects, 0);
        second.emit('open');
        second.emitData({ type: 'note-created', note: { id: 3 } });
        assert.equal(h.received.length, 2);
    });

    await test('stop 后关闭连接且不再回调；重启后旧实例仍被隔离', () => {
        FakeEventSource.instances = [];
        const h = makeStream();
        h.stream.start();
        const first = FakeEventSource.instances[0];
        first.emit('open');
        const event = { type: 'note-updated', note: { id: 1, content: 'x' } };
        first.emitData(event);
        assert.equal(h.received.length, 1);

        h.stream.stop();
        assert.equal(first.closed, true);
        assert.equal(h.stream.isActive(), false);
        first.emitData({ type: 'note-updated', note: { id: 1, content: 'after-stop' } });
        assert.equal(h.received.length, 1);

        h.stream.start();
        const second = FakeEventSource.instances[1];
        second.emit('open');
        second.emitData(event);
        assert.equal(h.received.length, 2);
        // 旧实例即使还有排队的回呼，也不能再交付
        first.emitData({ type: 'note-updated', note: { id: 1, content: 'stale' } });
        assert.equal(h.received.length, 2);
    });

    await test('getUrl 抛错或 EventSource 构造抛错不会卡死，且可再次 start', () => {
        FakeEventSource.instances = [];
        const errors = [];
        let mode = 'throw-url';
        const stream = eventsModule.createRealtimeStream({
            getUrl: () => {
                if (mode === 'throw-url') throw new Error('bad url');
                return 'http://srv/api/events?token=t';
            },
            EventSourceImpl: FakeEventSource,
            onError: error => errors.push(error)
        });
        assert.equal(stream.start(), false);
        assert.equal(stream.isActive(), false);
        assert.equal(errors.length, 1);
        mode = 'ok';
        assert.equal(stream.start(), true);
        assert.equal(stream.isActive(), true);
        stream.stop();
    });
}

// ────────────────────────────── notes.js ──────────────────────────────

function makeNotesHarness(overrides = {}) {
    const notes = overrides.notes || [
        { id: 1, title: 'One', content: 'hello', canEdit: true },
        { id: 2, title: 'Two', content: 'world', canEdit: true }
    ];
    const state = { activeId: overrides.activeId === undefined ? 1 : overrides.activeId };
    const log = [];
    const apiCalls = [];
    let token = overrides.token === undefined ? 'tok' : overrides.token;
    let demoEnabled = !!overrides.isDemoEnabled;
    let demoCalls = 0;

    const apiRequest = async (p, options = {}) => {
        apiCalls.push({ path: p, options });
        if (overrides.apiRequest) return overrides.apiRequest(p, options, apiCalls);
        return { ok: true };
    };

    const sync = notesModule.createNotesSync({
        apiRequest,
        isNetworkError: apiModule.isNetworkError,
        getNotes: () => notes,
        getActiveId: () => state.activeId,
        setActiveId: id => { state.activeId = id; },
        getToken: () => token,
        getBaseUrl: () => 'http://srv',
        isDemoEnabled: () => demoEnabled,
        demoRequest: async (p, options) => {
            demoCalls += 1;
            if (overrides.demoRequest) return overrides.demoRequest(p, options);
            return { ok: true };
        },
        fetchImpl: overrides.fetchImpl || (async () => ({ ok: true })),
        saveDelayMs: overrides.saveDelayMs === undefined ? 5 : overrides.saveDelayMs,
        hooks: {
            onDirty: () => log.push('dirty'),
            onSaving: () => log.push('saving'),
            onServerConnected: () => log.push('connected'),
            onServerDisconnected: () => log.push('disconnected'),
            onSaveSettled: () => log.push('settled'),
            onForbidden: () => log.push('forbidden'),
            onRemoteAppliedToEditor: remote => log.push(`editor:${remote.id}`),
            onNoteRowUpdated: note => log.push(`row:${note.id}`),
            onNoteRowRemoved: id => log.push(`removed:${id}`),
            onRemoteBadge: () => log.push('badge'),
            onRenderNoteList: () => log.push('render'),
            onSwitchNote: id => log.push(`switch:${id}`),
            onShowEmptyEditor: () => log.push('empty'),
            ...(overrides.hooks || {})
        }
    });

    return {
        notes, state, log, apiCalls, sync,
        get demoCalls() { return demoCalls; },
        setToken: value => { token = value; },
        setDemo: value => { demoEnabled = value; }
    };
}

const serverTwo = () => [
    { id: 2, title: 'Two', content: 'two-server', canEdit: true },
    { id: 1, title: 'One', content: 'one-server', canEdit: true }
];

async function testNotes() {
    console.log('\n[notes.js]');
    await test('replaceFromServer：替换清單、以首篇為 active、建立已同步基線', () => {
        const h = makeNotesHarness();
        h.sync.replaceFromServer(serverTwo());
        assert.deepEqual(h.notes.map(n => n.id), [2, 1]);
        assert.equal(h.state.activeId, 2);
        assert.ok(h.log.includes('render'));
        assert.ok(h.log.includes('switch:2'));
        assert.equal(h.sync.isDirty(2), false);
        assert.equal(h.sync.isDirty(1), false);
    });

    await test('自动保存：350ms 防抖合并、PUT 载荷、成功后清除脏标记并回调状态', async () => {
        const h = makeNotesHarness({ saveDelayMs: 5 });
        h.notes[0].content = 'edited once';
        h.sync.saveActive();
        h.notes[0].content = 'edited twice';
        h.sync.saveActive();
        assert.ok(h.log.includes('dirty'));
        assert.equal(h.apiCalls.length, 0);

        await sleep(25);
        assert.equal(h.apiCalls.length, 1);
        assert.equal(h.apiCalls[0].path, '/api/notes/1');
        assert.equal(h.apiCalls[0].options.method, 'PUT');
        assert.deepEqual(JSON.parse(h.apiCalls[0].options.body), { title: 'One', content: 'edited twice' });
        assert.ok(h.log.includes('saving'));
        assert.ok(h.log.includes('connected'));
        assert.ok(h.log.includes('settled'));
        assert.equal(h.sync.isDirty(1), false);
        assert.equal(h.sync.isSavePending(), false);
    });

    await test('只读筆記不触发保存；canEdit=false 时也不触发', async () => {
        const h = makeNotesHarness({ notes: [{ id: 1, title: 'RO', content: 'x', canEdit: false }] });
        h.sync.saveActive();
        await sleep(20);
        assert.equal(h.apiCalls.length, 0);
        assert.ok(!h.log.includes('dirty'));
    });

    await test('保存网络失败：回调断开状态、不进入已同步、不留下 savePending', async () => {
        await quietErrors(async () => {
            const h = makeNotesHarness({
                apiRequest: async () => { throw new TypeError('fetch failed'); }
            });
            h.notes[0].content = 'unsaved';
            h.sync.saveActive();
            await sleep(25);
            assert.ok(h.log.includes('saving'));
            assert.ok(h.log.includes('disconnected'));
            assert.ok(!h.log.includes('settled'));
            assert.equal(h.sync.isDirty(1), true);
            assert.equal(h.sync.isSavePending(), false);
        });
    });

    await test('保存 403：回调 forbidden，仍保持脏标记等待重新同步', async () => {
        await quietErrors(async () => {
            const h = makeNotesHarness({
                apiRequest: async () => { const e = new Error('API 403'); e.status = 403; throw e; }
            });
            h.notes[0].content = 'restricted';
            h.sync.saveActive();
            await sleep(25);
            assert.ok(h.log.includes('forbidden'));
            assert.ok(h.log.includes('settled'));
            assert.equal(h.sync.isDirty(1), true);
        });
    });

    await test('关窗前保存：带 Bearer token + keepalive，并取消未触发的防抖保存', async () => {
        const fetchCalls = [];
        const h = makeNotesHarness({
            saveDelayMs: 8,
            fetchImpl: async (url, init) => { fetchCalls.push({ url, init }); return { ok: true }; }
        });
        h.notes[0].content = 'closing edit';
        h.sync.saveActive();
        h.sync.saveActiveImmediately();
        assert.equal(fetchCalls.length, 1);
        assert.equal(fetchCalls[0].url, 'http://srv/api/notes/1');
        assert.equal(fetchCalls[0].init.method, 'PUT');
        assert.equal(fetchCalls[0].init.keepalive, true);
        assert.equal(fetchCalls[0].init.headers['Content-Type'], 'application/json');
        assert.equal(fetchCalls[0].init.headers.Authorization, 'Bearer tok');
        assert.deepEqual(JSON.parse(fetchCalls[0].init.body), { title: 'One', content: 'closing edit' });
        await sleep(20);
        assert.equal(h.apiCalls.length, 0); // 防抖计时器已取消
        assert.equal(h.sync.isDirty(1), false); // keepalive 成功后更新基線
    });

    await test('关窗前保存（演示模式）：只写 DemoMode，不调用 fetch', async () => {
        let fetched = false;
        const h = makeNotesHarness({
            isDemoEnabled: true,
            demoRequest: async () => {
                assert.equal(h.sync.isDirty(1), true);
                return { ok: true };
            },
            fetchImpl: async () => { fetched = true; return { ok: true }; }
        });
        h.notes[0].content = 'demo edit';
        h.sync.saveActiveImmediately();
        assert.equal(h.demoCalls, 1);
        assert.equal(fetched, false);
    });

    await test('未修改的页面退出：不发送 keepalive PUT（不能用旧内容覆盖其他客户端新保存的数据）', async () => {
        const fetchCalls = [];
        const h = makeNotesHarness({
            fetchImpl: async (url, init) => { fetchCalls.push({ url, init }); return { ok: true }; }
        });
        h.sync.replaceFromServer(serverTwo()); // active=2，已同步基線（內容與標題）建立
        assert.equal(h.sync.hasUnsavedChanges(2), false);
        h.sync.saveActiveImmediately();
        await sleep(5);
        assert.equal(fetchCalls.length, 0);
        assert.equal(h.apiCalls.length, 0);
    });

    await test('只改标题也算待保存修改：退出前发送最新标题；保存成功后退出不再发送', async () => {
        const fetchCalls = [];
        const h = makeNotesHarness({
            fetchImpl: async (url, init) => { fetchCalls.push({ url, init }); return { ok: true }; }
        });
        h.sync.replaceFromServer(serverTwo()); // active=2, title 'Two'
        h.notes[0].title = 'Title from pagehide';
        assert.equal(h.sync.isDirty(2), false); // 衝突判斷仍只看內容
        assert.equal(h.sync.hasUnsavedChanges(2), true);
        h.sync.saveActiveImmediately();
        assert.equal(fetchCalls.length, 1);
        assert.deepEqual(JSON.parse(fetchCalls[0].init.body), { title: 'Title from pagehide', content: 'two-server' });
        await sleep(5);
        assert.equal(h.sync.hasUnsavedChanges(2), false);
        h.sync.saveActiveImmediately();
        assert.equal(fetchCalls.length, 1);
    });

    await test('自动保存成功后退出不重复发送；改回原内容后防抖到期也不发送 PUT', async () => {
        const fetchCalls = [];
        const h = makeNotesHarness({
            saveDelayMs: 5,
            fetchImpl: async (url, init) => { fetchCalls.push({ url, init }); return { ok: true }; }
        });
        h.sync.replaceFromServer(serverTwo()); // active=2
        h.notes[0].content = 'auto saved';
        h.sync.saveActive();
        await sleep(25);
        assert.equal(h.apiCalls.length, 1);
        assert.equal(h.sync.hasUnsavedChanges(2), false);
        h.sync.saveActiveImmediately();
        assert.equal(fetchCalls.length, 0);

        // 改成 B 再改回已同步的 A：防抖到期時不產生無意義的 PUT
        h.notes[0].content = 'B';
        h.sync.saveActive();
        h.notes[0].content = 'auto saved';
        h.sync.saveActive();
        await sleep(25);
        assert.equal(h.apiCalls.length, 1); // 仍只有第一次自動保存
        assert.equal(h.sync.hasUnsavedChanges(2), false);
    });

    await test('保存失败后页面退出：仍有未保存修改，退出前会再尝试一次 keepalive PUT', async () => {
        await quietErrors(async () => {
            const fetchCalls = [];
            const h = makeNotesHarness({
                saveDelayMs: 5,
                apiRequest: async () => { throw new TypeError('fetch failed'); },
                fetchImpl: async (url, init) => { fetchCalls.push({ url, init }); return { ok: true }; }
            });
            h.sync.replaceFromServer(serverTwo());
            h.notes[0].content = 'still unsaved';
            h.sync.saveActive();
            await sleep(25);
            assert.equal(h.sync.hasUnsavedChanges(2), true);
            h.sync.saveActiveImmediately();
            assert.equal(fetchCalls.length, 1);
            assert.equal(fetchCalls[0].init.keepalive, true);
            assert.deepEqual(JSON.parse(fetchCalls[0].init.body), { title: 'Two', content: 'still unsaved' });
        });
    });

    await test('远端更新：非当前筆記直接套用；当前乾淨筆記套用编辑器回调；脏時只进 pending', () => {
        const h = makeNotesHarness();
        h.sync.replaceFromServer(serverTwo()); // active = 2

        h.sync.handleRemoteUpdate({ id: 1, title: 'One remote', content: 'remote-1' });
        assert.equal(h.notes[1].content, 'remote-1');
        assert.ok(h.log.includes('row:1'));
        assert.equal(h.sync.hasPending(2), false);

        h.sync.handleRemoteUpdate({ id: 2, title: 'Two remote', content: 'remote-2' });
        assert.equal(h.notes[0].content, 'remote-2');
        assert.ok(h.log.includes('editor:2'));
        assert.equal(h.sync.isDirty(2), false);

        h.notes[0].content = 'local edit';
        h.sync.handleRemoteUpdate({ id: 2, title: 'Two remote again', content: 'remote-2b' });
        assert.equal(h.notes[0].content, 'local edit');
        assert.equal(h.sync.hasPending(2), true);
        assert.equal(h.sync.takePending(2), null); // 脏時不採用

        h.notes[0].content = 'remote-2'; // 回到已同步內容
        const pending = h.sync.takePending(2);
        assert.ok(pending);
        assert.equal(pending.content, 'remote-2b');
        // 實際套用由頁面的 switchNote 完成
        h.notes[0].title = pending.title;
        h.notes[0].content = pending.content;
        assert.equal(h.sync.isDirty(2), false);
        assert.equal(h.sync.hasPending(2), false);

        // 点击提示：直接套用并清除 pending
        h.notes[0].content = 'dirty again';
        h.sync.handleRemoteUpdate({ id: 2, title: 'R3', content: 'remote-3' });
        assert.equal(h.sync.hasPending(2), true);
        h.sync.applyRemoteNote({ id: 2, title: 'R3', content: 'remote-3' });
        assert.equal(h.notes[0].content, 'remote-3');
        assert.equal(h.sync.hasPending(2), false);
        assert.equal(h.sync.isDirty(2), false);
    });

    await test('新建筆記的伺服器回應記為已同步基線：未再編輯時退出不會重送 PUT', async () => {
        const fetchCalls = [];
        const h = makeNotesHarness({
            fetchImpl: async (url, init) => { fetchCalls.push({ url, init }); return { ok: true }; }
        });
        const created = { id: 9, title: '未命名筆記', content: '開始撰寫你的筆記…', canEdit: true };
        h.notes.push(created);
        h.state.activeId = 9;
        assert.equal(h.sync.hasUnsavedChanges(9), true); // 尚未記基線
        h.sync.markSynced(created);
        assert.equal(h.sync.hasUnsavedChanges(9), false);
        assert.equal(h.sync.isDirty(9), false);
        h.sync.saveActiveImmediately();
        assert.equal(fetchCalls.length, 0);
    });

    await test('远端未知笔记的更新 / 新建：触发重新拉取清單', async () => {
        const h = makeNotesHarness({
            apiRequest: async () => [{ id: 9, title: 'Nine', content: 'nine' }]
        });
        h.sync.replaceFromServer(serverTwo());
        h.sync.handleRemoteUpdate({ id: 99, title: 'X', content: 'x' });
        await sleep(5);
        assert.deepEqual(h.notes.map(n => n.id), [9]);

        const h2 = makeNotesHarness({
            apiRequest: async () => [{ id: 8, title: 'Eight', content: 'eight' }]
        });
        h2.sync.replaceFromServer(serverTwo());
        await h2.sync.handleRemoteCreated();
        assert.deepEqual(h2.notes.map(n => n.id), [8]);
    });

    await test('远端删除：移除筆記、清掉状态；删 current 会切到下一篇，删空显示空编辑器', () => {
        const h = makeNotesHarness({
            notes: [
                { id: 1, title: 'One', content: 'a', canEdit: true },
                { id: 2, title: 'Two', content: 'b', canEdit: true },
                { id: 3, title: 'Three', content: 'c', canEdit: true }
            ]
        });
        h.sync.replaceFromServer(h.notes.map(n => ({ ...n }))); // active=1
        h.sync.handleRemoteDeleted(2);
        assert.deepEqual(h.notes.map(n => n.id), [1, 3]);
        assert.ok(h.log.includes('removed:2'));
        assert.equal(h.state.activeId, 1);

        h.sync.handleRemoteDeleted(1);
        assert.deepEqual(h.notes.map(n => n.id), [3]);
        assert.equal(h.state.activeId, 3);
        assert.ok(h.log.includes('switch:3'));

        h.sync.handleRemoteDeleted(3);
        assert.equal(h.notes.length, 0);
        assert.equal(h.state.activeId, undefined);
        assert.ok(h.log.includes('empty'));
    });

    await test('mergeFromServer：保留正在编辑的本地内容，但基線换成服务器已确认内容', () => {
        const h = makeNotesHarness();
        h.sync.replaceFromServer(serverTwo()); // active=2
        h.notes[0].content = 'local dirty';

        h.sync.mergeFromServer([
            { id: 1, title: 'One server2', content: 'one-server2', canEdit: true },
            { id: 2, title: 'Two server2', content: 'two-server2', canEdit: true }
        ]);
        const activeAfterMerge = h.notes.find(note => note.id === 2);
        assert.equal(activeAfterMerge.content, 'local dirty');
        assert.equal(h.sync.isDirty(2), true);
        assert.equal(h.notes.find(note => note.id === 1).content, 'one-server2');
        assert.equal(h.state.activeId, 2);

        // 还原成服务器内容后即不再脏
        activeAfterMerge.content = 'two-server2';
        assert.equal(h.sync.isDirty(2), false);
    });

    await test('mergeFromServer：当前筆記已不在服务器清單时，选中第一篇', () => {
        const h = makeNotesHarness();
        h.sync.replaceFromServer(serverTwo()); // active=2
        h.sync.mergeFromServer([{ id: 1, title: 'One', content: 'one', canEdit: true }]);
        assert.deepEqual(h.notes.map(n => n.id), [1]);
        assert.equal(h.state.activeId, 1);
        assert.ok(h.log.includes('switch:1'));
    });

    await test('syncFromServer 单飞：并发只发一次请求；进行中再次要求会在结束后尾随一次', async () => {
        const pendingResolvers = [];
        const paths = [];
        const h = makeNotesHarness({
            apiRequest: (p) => {
                paths.push(p);
                return new Promise(resolve => pendingResolvers.push(resolve));
            }
        });
        h.sync.replaceFromServer(serverTwo());

        const first = h.sync.syncFromServer();
        const second = h.sync.syncFromServer();
        const third = h.sync.syncFromServer();
        assert.equal(paths.length, 1);
        assert.equal(paths[0], '/api/notes');

        pendingResolvers.shift()([{ id: 1, title: 'One', content: 'one-merged', canEdit: true }]);
        await sleep(5);
        // 第一次请求结束；期间排队的通知触发一次尾随同步
        assert.equal(paths.length, 2);
        pendingResolvers.shift()([{ id: 1, title: 'One', content: 'one-final', canEdit: true }]);
        await first;
        await second;
        await third;
        assert.equal(h.notes[0].content, 'one-final');
        assert.equal(h.state.activeId, 1);
        assert.equal(pendingResolvers.length, 0);
    });

    await test('syncFromServer：没有 token 不发请求；reset 后旧回应不写入（退出后不再接收）', async () => {
        const pending = [];
        const h = makeNotesHarness({
            apiRequest: () => new Promise(resolve => pending.push(resolve))
        });
        h.sync.replaceFromServer(serverTwo());
        h.notes[0].content = 'local-dirty';

        const request = h.sync.syncFromServer();
        assert.equal(pending.length, 1);
        h.sync.reset();
        pending.shift()([{ id: 2, title: 'Server', content: 'stale-after-reset', canEdit: true }]);
        await request;
        assert.equal(h.notes[0].content, 'local-dirty'); // 旧回应被丢弃，未 merge

        h.setToken(null);
        const count = pending.length;
        await h.sync.syncFromServer();
        assert.equal(pending.length, count);
    });

    await test('reset：取消待触发的防抖保存；forget 清掉单篇状态', async () => {
        const h = makeNotesHarness({ saveDelayMs: 5 });
        h.sync.replaceFromServer(serverTwo());
        h.notes[0].content = 'dirty';
        h.sync.saveActive();
        h.sync.reset();
        await sleep(25);
        assert.equal(h.apiCalls.length, 0);
        assert.equal(h.sync.isSavePending(), false);

        h.sync.replaceFromServer(serverTwo());
        h.notes[0].content = 'dirty2';
        h.sync.handleRemoteUpdate({ id: 2, title: 'R', content: 'remote' });
        assert.equal(h.sync.hasPending(2), true);
        h.sync.forget(2);
        assert.equal(h.sync.hasPending(2), false);
    });

    await test('退出（reset）时在途保存被作废：旧响应不更新基線，也不回调已同步／连接状态', async () => {
        let resolveSave;
        const h = makeNotesHarness({
            saveDelayMs: 5,
            apiRequest: () => new Promise(resolve => { resolveSave = resolve; })
        });
        h.sync.replaceFromServer(serverTwo()); // active=2
        h.notes[0].content = 'in-flight edit';
        h.sync.saveActive();
        await sleep(20); // 防抖已到期，PUT 在途
        assert.ok(h.log.includes('saving'));
        assert.equal(typeof resolveSave, 'function');

        h.sync.reset(); // 登出／切換伺服器
        resolveSave({ ok: true });
        await sleep(10);
        assert.ok(!h.log.includes('connected'));
        assert.ok(!h.log.includes('settled'));
        assert.equal(h.sync.isSavePending(), false);
        // reset 清空了基線，舊回應不可把這次在途保存標成已同步
        assert.equal(h.sync.hasUnsavedChanges(2), true);
    });
}

// ─────────────────────── index.html / package.json 静态接线 ───────────────────────

async function testWiring() {
    console.log('\n[wiring / build]');
    const indexHtml = fs.readFileSync(path.join(ROOT, 'index.html'), 'utf8');
    const pkg = JSON.parse(fs.readFileSync(path.join(ROOT, 'package.json'), 'utf8'));
    const eventsSource = fs.readFileSync(path.join(ROOT, 'frontend/js/events.js'), 'utf8');

    await test('index.html 依 api → events → notes → 主脚本的次序加载模块', () => {
        const apiAt = indexHtml.indexOf('src="frontend/js/api.js"');
        const eventsAt = indexHtml.indexOf('src="frontend/js/events.js"');
        const notesAt = indexHtml.indexOf('src="frontend/js/notes.js"');
        const mainAt = indexHtml.indexOf('createApiClient, isNetworkError } = window.CollabNote.api');
        assert.ok(apiAt > 0 && eventsAt > apiAt && notesAt > eventsAt && mainAt > notesAt);
    });

    await test('主脚本已改用三個模組，且不再保留旧的请求/ SSE/合并实现', () => {
        assert.ok(indexHtml.includes('window.CollabNote.notes.createNotesSync'));
        assert.ok(indexHtml.includes('window.CollabNote.events.createRealtimeStream'));
        assert.ok(indexHtml.includes('const apiClient = createApiClient('));
        assert.ok(!/function\s+apiRequest\s*\(/.test(indexHtml));
        assert.ok(!/new\s+EventSource\s*\(/.test(indexHtml));
        assert.ok(!/lastSyncedContent|pendingRemoteNotes/.test(indexHtml));
        assert.ok(!/function\s+mergeServerNotes\s*\(/.test(indexHtml));
    });

    await test('保留旧接口过渡：__apiRequest / __getAuthToken / __getApiBaseUrl / __financeBridge', () => {
        assert.ok(indexHtml.includes('window.__apiRequest = apiRequest;'));
        assert.ok(indexHtml.includes('window.__getAuthToken = () => authToken;'));
        assert.ok(indexHtml.includes('window.__getApiBaseUrl = () => apiBaseUrl;'));
        assert.ok(indexHtml.includes('window.__financeBridge = { apiRequest, getToken: () => authToken, getBaseUrl: () => apiBaseUrl };'));
    });

    await test('演示模式分支保留：api demo 短路、notes demo 保存、demo 登录入口', () => {
        assert.ok(indexHtml.includes('isDemoEnabled: () => !!(window.DemoMode && window.DemoMode.enabled)'));
        assert.ok(indexHtml.includes('demoRequest: (path, options) => window.DemoMode.request(path, options)'));
        assert.ok(indexHtml.includes("authDemo.addEventListener('click'"));
        assert.ok(indexHtml.includes('window.DemoMode.enter()'));
    });

    await test('统一退出清理已接入 showAuthScreen / logout / pagehide，并管理好友轮询', () => {
        assert.ok(indexHtml.includes('function stopSessionSubscriptions()'));
        assert.ok(indexHtml.includes('stopSessionSubscriptions();') && indexHtml.indexOf('stopSessionSubscriptions();', indexHtml.indexOf('function showAuthScreen')) > 0);
        assert.ok(indexHtml.includes('window.addEventListener(\'pagehide\', function(event)'));
        assert.ok(indexHtml.includes('saveActiveNoteImmediately();'));
        assert.ok(indexHtml.includes('if (!event.persisted) stopSessionSubscriptions();'));
        assert.ok(indexHtml.includes('let friendsPollTimer = null;'));
        assert.ok(indexHtml.includes('startFriendsPoll();'));
        assert.ok(indexHtml.includes('stopFriendsPoll();'));
    });

    await test('index.html 的 inline script 全部可编译；外部 script 路径存在', () => {
        const re = /<script(?:\s+src="([^"]+)")?>([\s\S]*?)<\/script>/g;
        let match;
        let inlineCount = 0;
        const external = [];
        while ((match = re.exec(indexHtml))) {
            if (match[1]) { external.push(match[1]); continue; }
            inlineCount += 1;
            new vm.Script(match[2], { filename: `index.html#inline-${inlineCount}` });
        }
        assert.ok(inlineCount >= 7);
        for (const src of external) {
            assert.ok(fs.existsSync(path.join(ROOT, src)), `missing script ${src}`);
        }
        for (const src of ['frontend/js/api.js', 'frontend/js/events.js', 'frontend/js/notes.js']) {
            assert.ok(external.includes(src), `index does not load ${src}`);
        }
    });

    await test('打包清单只匹配三个生产脚本；自检脚本在 tests/，不入包', () => {
        assert.ok(Array.isArray(pkg.build.files));
        for (const script of ['frontend/js/api.js', 'frontend/js/events.js', 'frontend/js/notes.js']) {
            assert.ok(pkg.build.files.includes(script), `build.files should list ${script}`);
        }
        assert.ok(!pkg.build.files.includes('frontend/js/**'));
        assert.equal(pkg.build.files.filter(item => item.startsWith('frontend/js/')).length, 3);
        assert.ok(pkg.build.files.includes('index.html'));
        assert.ok(pkg.build.files.includes('frontend/css/**'));
        assert.ok(pkg.build.files.includes('frontend/vendor/**'));
        assert.ok(pkg.build.files.includes('demo-mode.js'));
        const productionScripts = fs.readdirSync(path.join(ROOT, 'frontend/js'))
            .filter(name => !name.startsWith('.'))
            .sort();
        assert.deepEqual(productionScripts, ['api.js', 'events.js', 'notes.js']);
        assert.ok(!pkg.build.files.some(item => /selftest|tests\//.test(item)));
        assert.ok(fs.existsSync(path.join(ROOT, 'tests/p3-11-selftest.js')));
        assert.ok(!fs.existsSync(path.join(ROOT, 'frontend/js/selftest.js')));
    });

    await test('EventSource 只在 events.js 中创建；模块可在 Node 中 require', () => {
        assert.ok(eventsSource.includes('new EventSourceImpl(url)'));
        // 不做按 JSON 内容的去重（会吞掉 ledger-changed、A→B→A 等合法更新，并缓存大笔记）
        assert.ok(!/fingerprintEvent|duplicateCount|replayWindow|burstWindow|recentTtl/.test(eventsSource));
        assert.equal(typeof apiModule.createApiClient, 'function');
        assert.equal(typeof eventsModule.createRealtimeStream, 'function');
        assert.equal(typeof notesModule.createNotesSync, 'function');
    });
}

(async function main() {
    await testApi();
    await testEvents();
    await testNotes();
    await testWiring();
    console.log(`\n${passed} passed, ${failures.length} failed`);
    if (failures.length) {
        console.error('Failed:', failures.join(' | '));
        process.exit(1);
    }
})();
