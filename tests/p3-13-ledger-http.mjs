import assert from 'node:assert/strict';
import { randomBytes } from 'node:crypto';
import { readFile, writeFile } from 'node:fs/promises';
import { get } from 'node:http';
import { setTimeout as delay } from 'node:timers/promises';

const actors = ['owner', 'admin', 'editor', 'viewer', 'outsider'];
const timestampKeys = new Set([
  'createdAt', 'created_at', 'updatedAt', 'updated_at', 'deletedAt', 'deleted_at',
  'occurredAt', 'occurred_at',
]);

function positiveId(value, label) {
  assert.ok(Number.isSafeInteger(value) && value > 0, `${label} must be a positive integer`);
  return value;
}

function timestamp(value, label) {
  assert.equal(typeof value, 'string', label);
  assert.match(value, /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})?$/, label);
  assert.ok(Number.isFinite(Date.parse(value)), label);
}

function compareShape(left, right) {
  const mismatches = [];
  if (JSON.stringify(Object.keys(left)) !== JSON.stringify(Object.keys(right))) {
    mismatches.push('capture labels and order');
    console.error('FAIL parity capture labels and order');
  }
  for (const label of new Set([...Object.keys(left), ...Object.keys(right)])) {
    try {
      assert.deepEqual(left[label], right[label], `JSON/MySQL parity: ${label}`);
      console.log(`PASS parity ${label}`);
    } catch (error) {
      mismatches.push(label);
      console.error(`FAIL parity ${label}: ${error.message}`);
    }
  }
  assert.equal(mismatches.length, 0, `Mismatches: ${mismatches.join(', ')}`);
}

async function run(port, capturePath) {
  assert.ok(/^\d+$/.test(port) && Number(port) > 1024 && Number(port) < 65536,
    'supply a dedicated loopback application port');
  const origin = `http://127.0.0.1:${port}/api`;
  const prefix = `p313r_${randomBytes(4).toString('hex')}`;
  const usernames = Object.fromEntries(actors.map((actor) => [actor, `${prefix}_${actor}`]));
  const session = {};
  const streams = new Map();
  const capture = {};
  const failures = [];

  function check(label, assertion) {
    try {
      assertion();
      console.log(`PASS ${label}`);
    } catch (error) {
      failures.push(label);
      console.error(`FAIL ${label}: ${error.message}`);
    }
  }

  function normalize(value, key, label) {
    if (timestampKeys.has(key) && value !== null) {
      check(`${label}.${key} timestamp format`, () => timestamp(value, label));
      try {
        timestamp(value, label);
        return '<timestamp>';
      } catch {
        return value;
      }
    }
    if (Array.isArray(value)) {
      const entries = value.map((entry) => normalize(entry, undefined, label));
      return key === 'members'
        ? entries.sort((a, b) => String(a.username).localeCompare(String(b.username))) : entries;
    }
    if (value !== null && typeof value === 'object') {
      return Object.fromEntries(Object.entries(value).map(([field, entry]) => [field, normalize(entry, field, label)]));
    }
    if (typeof value === 'string') {
      return value.replaceAll(prefix, 'fixture');
    }
    return value;
  }

  function record(label, value) {
    capture[label.replaceAll(prefix, 'fixture')] = normalize(value, undefined, label);
  }

  async function request(label, method, path, status, actor, payload, save = true) {
    const headers = {};
    if (actor) headers.Authorization = `Bearer ${session[actor].token}`;
    if (payload !== undefined) headers['Content-Type'] = 'application/json';
    const response = await fetch(origin + path, {
      method, headers, body: JSON.stringify(payload), signal: AbortSignal.timeout(5000),
    });
    const body = await response.json();
    check(`${label} HTTP ${status}`, () => assert.equal(response.status, status));
    if (save) record(label, { status: response.status, body });
    return body;
  }

  function openStream(actor) {
    return new Promise((resolve, reject) => {
      const stream = { events: [], error: null, request: null };
      streams.set(actor, stream);
      const timer = setTimeout(() => reject(new Error(`${actor} SSE did not acknowledge`)), 4000);
      stream.request = get(origin + '/events', {
        headers: { Authorization: `Bearer ${session[actor].token}` },
      }, (response) => {
        if (response.statusCode !== 200 || !response.headers['content-type']?.startsWith('text/event-stream')) {
          clearTimeout(timer);
          reject(new Error(`${actor} SSE handshake failed (${response.statusCode})`));
          response.resume();
          return;
        }
        let buffer = '';
        response.setEncoding('utf8');
        response.on('data', (chunk) => {
          buffer += chunk;
          while (buffer.includes('\n')) {
            const end = buffer.indexOf('\n');
            const line = buffer.slice(0, end).trimEnd();
            buffer = buffer.slice(end + 1);
            if (line === ': connected') {
              clearTimeout(timer);
              resolve();
            }
            if (line.startsWith('data:')) {
              try {
                const event = JSON.parse(line.slice(5));
                if (event.type === 'ledger-changed') stream.events.push(event);
              } catch (error) {
                stream.error = error;
              }
            }
          }
        });
        response.on('end', () => { stream.error = new Error(`${actor} SSE ended`); });
        response.on('error', (error) => { stream.error = error; });
      });
      stream.request.on('error', (error) => {
        clearTimeout(timer);
        stream.error = error;
        reject(error);
      });
    });
  }

  function event(actor, ledgerId) {
    return { type: 'ledger-changed', ledgerId, sid: session[actor].sid };
  }

  async function assertEvents(label, expectedByActor = {}) {
    const deadline = Date.now() + 3000;
    while (Date.now() < deadline && [...streams].some(([actor, stream]) =>
      !stream.error && stream.events.length < (expectedByActor[actor]?.length ?? 0))) {
      await delay(20);
    }
    // Keep streams open across operations, including negative assertions.
    await delay(400);
    const received = {};
    for (const [actor, stream] of streams) {
      const events = stream.events.splice(0);
      check(`${label} SSE ${actor}`, () => {
        assert.ifError(stream.error);
        assert.deepEqual(events, expectedByActor[actor] ?? []);
      });
      received[actor] = events.map((receivedEvent) => ({
        ...receivedEvent,
        sid: actors.find((sender) => session[sender].sid === receivedEvent.sid) ?? receivedEvent.sid,
      }));
    }
    record(`${label} SSE`, received);
  }

  try {
    for (const actor of actors) {
      session[actor] = await request(`register ${actor}`, 'POST', '/auth/register', 201, null, {
        username: usernames[actor], password: 'p313_review_fixture',
      }, false);
      assert.equal(session[actor].username, usernames[actor]);
      assert.ok(session[actor].token && session[actor].sid, `${actor} session fields`);
    }

    const profile = await request('update editor profile', 'POST', '/auth/profile', 200, 'editor', {
      displayName: '驗收編輯者', title: '獨立驗收',
    }, false);
    check('editor profile echo', () => {
      assert.equal(profile.displayName, '驗收編輯者');
      assert.equal(profile.title, '獨立驗收');
    });

    const created = await request('create ledger', 'POST', '/ledgers', 201, 'owner', {
      name: 'P3-13 acceptance fixture', budget: 81.5,
    });
    const ledgerId = positiveId(created.id, 'ledger id');
    const ledger = `/ledgers/${ledgerId}`;
    const members = `${ledger}/members`;
    const transactions = `${ledger}/transactions`;
    const historyUrl = `${ledger}/history`;
    const restoreUrl = `${ledger}/restore`;

    for (const actor of ['admin', 'editor', 'viewer']) {
      await request(`add ${actor}`, 'POST', members, 200, 'owner', { username: usernames[actor], role: actor });
    }
    await Promise.all(['viewer', 'outsider'].map(openStream));

    const membership = await request('read member profiles', 'GET', members, 200, 'viewer');
    check('member fields and values', () => {
      assert.equal(membership.myRole, 'viewer');
      const expected = actors.slice(0, 4).map((actor) => ({
        username: usernames[actor], role: actor,
        displayName: actor === 'editor' ? '驗收編輯者' : usernames[actor],
        title: actor === 'editor' ? '獨立驗收' : '团队成员', avatarUrl: null,
      }));
      const actual = membership.members.map(({ username, role, displayName, title, avatarUrl }) =>
        ({ username, role, displayName, title, avatarUrl }));
      assert.deepEqual(actual.sort((a, b) => a.username.localeCompare(b.username)),
        expected.sort((a, b) => a.username.localeCompare(b.username)));
    });

    const roleProbe = await request('create role probe ledger', 'POST', '/ledgers', 201, 'owner', {
      name: 'Owner role probe', budget: 0,
    });
    const probeMembers = `/ledgers/${positiveId(roleProbe.id, 'role probe id')}/members`;
    await request('assign probe admin', 'POST', probeMembers, 200, 'owner', {
      username: usernames.admin, role: 'admin',
    });
    await request('assign probe viewer', 'POST', probeMembers, 200, 'owner', {
      username: usernames.viewer, role: 'viewer',
    });
    await assertEvents('assign probe viewer', { viewer: [event('owner', roleProbe.id)] });
    const probeBefore = await request('owner probe members before role attack', 'GET', probeMembers, 200, 'owner');
    for (const role of ['viewer', 'editor', 'admin']) {
      await request(`admin cannot set owner role to ${role}`, 'POST', probeMembers, 403, 'admin', {
        username: usernames.owner, role,
      });
    }
    const ownerMembership = await request('owner still has owner role', 'GET', probeMembers, 200, 'owner');
    check('owner membership unchanged', () => {
      assert.equal(ownerMembership.myRole, 'owner');
      assert.deepEqual(ownerMembership.members, probeBefore.members);
    });
    await assertEvents('rejected owner updates');

    const draft = {
      type: 'expense', amount: 25.75, category: 'travel', note: 'fixture before first deletion',
      paidBy: usernames.viewer, splitMembers: [usernames.editor, usernames.viewer, usernames.outsider],
    };
    const transaction = await request('create transaction', 'POST', transactions, 201, 'editor', draft);
    const transactionId = positiveId(transaction.id, 'transaction id');
    const transactionUrl = `${transactions}/${transactionId}`;
    await assertEvents('create transaction', { viewer: [event('editor', ledgerId)] });

    async function readTransaction(label, note, deleted = false) {
      const rows = await request(label, 'GET', transactions + (deleted ? '?deleted=1' : ''), 200,
        deleted ? 'owner' : 'viewer');
      check(`${label} transaction fields and status`, () => {
        assert.equal(rows.length, 1);
        const row = rows[0];
        assert.equal(row.deleted, deleted);
        if (deleted) timestamp(row.deleted_at, 'transaction deleted_at');
        else assert.equal(row.deleted_at, null);
        timestamp(row.occurredAt, 'transaction occurredAt');
        assert.deepEqual({
          id: row.id, type: row.type, amount: row.amount, category: row.category,
          note: row.note, createdBy: row.createdBy, paidBy: row.paidBy, splitMembers: row.splitMembers,
        }, { ...draft, id: transactionId, note, createdBy: usernames.editor,
          splitMembers: [usernames.editor, usernames.viewer] });
      });
      return rows[0];
    }

    function checkHistoryRow(row, action, actor) {
      positiveId(row.id, 'history id');
      assert.equal(row.action, action);
      assert.equal(row.entityType, 'transaction');
      assert.equal(row.entityId, transactionId);
      assert.equal(row.actor, usernames[actor]);
      timestamp(row.createdAt, 'history createdAt');
      assert.ok(Object.hasOwn(row, 'snapshot'), 'history snapshot must be present');
    }

    async function deleteTransaction(label, previous, note) {
      await request(`${label} delete transaction`, 'DELETE', transactionUrl, 200, 'admin');
      await assertEvents(`${label} delete transaction`, { viewer: [event('admin', ledgerId)] });
      const hidden = await request(`${label} deleted transaction hidden from viewer`,
        'GET', `${transactions}?deleted=1`, 200, 'viewer');
      check(`${label} viewer sees no deleted transaction`, () => assert.deepEqual(hidden, []));
      const row = await readTransaction(`${label} owner reads deleted transaction`, note, true);
      const history = await request(`${label} deletion history`, 'GET', historyUrl, 200, 'viewer');
      assert.ok(Array.isArray(history) && history[0], `${label} deletion history exists`);
      check(`${label} exactly one delete history`, () => {
        checkHistoryRow(history[0], 'delete', 'admin');
        assert.deepEqual(history.slice(1), previous);
        assert.ok(!previous.some((entry) => entry.id === history[0].id), 'fresh history ID');
      });
      check(`${label} deletion snapshot`, () => {
        const snapshot = history[0].snapshot;
        assert.ok(snapshot && typeof snapshot === 'object' && !Array.isArray(snapshot));
        for (const key of ['id', 'type', 'amount', 'category', 'note']) {
          assert.deepEqual(snapshot[key], row[key], `snapshot field ${key}`);
        }
      });
      return history;
    }

    async function restoreTransaction(label, previous, note) {
      const historyId = previous[0].id;
      await request(`${label} restore transaction`, 'POST', restoreUrl, 200, 'owner', { historyId });
      await assertEvents(`${label} restore transaction`, { viewer: [event('owner', ledgerId)] });
      await readTransaction(`${label} read restored transaction`, note);
      const current = await request(`${label} restoration history`, 'GET', historyUrl, 200, 'owner');
      check(`${label} exactly one restore history`, () => {
        checkHistoryRow(current[0], 'restore', 'owner');
        assert.deepEqual(current.slice(1), previous);
        assert.ok(!previous.some((row) => row.id === current[0].id), 'fresh history ID');
      });
      return current;
    }

    async function deniedRestore(label, historyId, status, previous, actor = 'owner') {
      await request(label, 'POST', restoreUrl, status, actor, { historyId });
      await assertEvents(label);
      const current = await request(`${label} history`, 'GET', historyUrl, 200, 'owner');
      check(`${label} leaves history unchanged`, () => assert.deepEqual(current, previous));
    }

    await readTransaction('read original transaction', draft.note);
    const firstDelete = await deleteTransaction('first', [], draft.note);
    const firstDeleteId = firstDelete[0].id;
    await deniedRestore('admin cannot restore', firstDeleteId, 403, firstDelete, 'admin');
    const firstRestore = await restoreTransaction('first', firstDelete, draft.note);
    const firstRestoreId = firstRestore.find((row) => row.action === 'restore')?.id;
    await deniedRestore('repeated restore', firstDeleteId, 404, firstRestore);

    const secondNote = 'fixture before second deletion';
    await request('edit restored transaction', 'PUT', transactionUrl, 200, 'editor', { note: secondNote });
    await assertEvents('edit restored transaction', { viewer: [event('editor', ledgerId)] });
    const secondDelete = await deleteTransaction('second', firstRestore, secondNote);
    await deniedRestore('old deletion ID cannot restore new deletion', firstDeleteId, 404, secondDelete);
    if (firstRestoreId) {
      await deniedRestore('restore history ID cannot restore new deletion', firstRestoreId, 404, secondDelete);
    } else {
      check('first restore ID exists for replay check', () => assert.ok(firstRestoreId));
    }
    const stillHidden = await request('transaction stays hidden after stale restores', 'GET', transactions, 200, 'viewer');
    check('stale restores leave transaction deleted', () => assert.deepEqual(stillHidden, []));
    const secondRestore = await restoreTransaction('second', secondDelete, secondNote);
    await deniedRestore('repeated latest restore', secondDelete[0].id, 404, secondRestore);

    await openStream('editor');
    await request('remove viewer', 'DELETE', `${members}/${usernames.viewer}`, 200, 'admin');
    await assertEvents('remove viewer', { viewer: [event('admin', ledgerId)] });
    await request('remove viewer revokes access', 'GET', transactions, 403, 'viewer');
    await request('add viewer back before ledger deletion', 'POST', members, 200, 'admin', {
      username: usernames.viewer, role: 'viewer',
    });
    await assertEvents('add viewer back before ledger deletion', {
      viewer: [event('admin', ledgerId)],
    });
    await request('delete ledger', 'DELETE', ledger, 200, 'admin');
    await assertEvents('delete ledger', { editor: [event('admin', ledgerId)], viewer: [event('admin', ledgerId)] });

    const endpoints = [
      ['GET', members], ['GET', transactions], ['GET', `${transactions}?deleted=1`],
      ['GET', historyUrl], ['GET', `${ledger}/settlement`], ['PUT', ledger, { name: 'forbidden' }],
      ['DELETE', ledger], ['POST', members, { username: usernames.outsider, role: 'viewer' }],
      ['DELETE', `${members}/${usernames.editor}`], ['POST', transactions, { amount: 10 }],
      ['PUT', transactionUrl, { note: 'forbidden' }], ['DELETE', transactionUrl],
      ['POST', restoreUrl, { historyId: secondDelete[0].id }],
    ];
    for (const actor of actors) {
      const ledgers = await request(`${actor} lists ledgers after deletion`, 'GET', '/ledgers', 200, actor);
      check(`${actor} list hides deleted ledger`, () => assert.ok(ledgers.every((row) => row.id !== ledgerId)));
    }
    for (const [method, path, body] of endpoints) {
      for (const actor of ['owner', 'admin', 'editor', 'viewer', 'outsider', null]) {
        await request(`${actor ?? 'unauthenticated'} after deletion ${method} ${path.slice(ledger.length) || '/'}`,
          method, path, actor ? 403 : 401, actor, body);
      }
    }
    await assertEvents('rejected operations on deleted ledger');
  } finally {
    for (const stream of streams.values()) stream.request?.destroy();
    await writeFile(capturePath, JSON.stringify(capture, null, 2) + '\n', { flag: 'wx' });
  }
  assert.equal(failures.length, 0, `${failures.length} failed assertions: ${failures.join(', ')}`);
}

const [mode, first, second] = process.argv.slice(2);
if (mode === 'run' && first && second) {
  await run(first, second);
} else if (mode === 'compare' && first && second) {
  const [left, right] = await Promise.all([first, second].map(async (path) => JSON.parse(await readFile(path, 'utf8'))));
  compareShape(left, right);
} else {
  throw new Error('Usage: node ledger-acceptance.mjs run PORT NEW_CAPTURE.json | compare JSON_CAPTURE MYSQL_CAPTURE');
}
