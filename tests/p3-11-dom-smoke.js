/*
 * P3-11 頁面整合煙霧測試（Node + 輕量 DOM stub；不啟動 Electron 或後端）
 *
 *   node tests/p3-11-dom-smoke.js
 *
 * 在 vm 中載入 api/events/notes 三個模組與 index.html 的主 inline script，
 * 驗證：登入畫面初始化 → 演示模式進入 → 筆記清單渲染 → 標題/內容防抖保存
 * → 未修改 pagehide 不送 PUT → 有未保存修改的 pagehide 會送出最後一次修改
 * → 登出清理並回到登入畫面。
 */
'use strict';
const fs = require('fs');
const path = require('path');
const vm = require('vm');
const assert = require('assert');

const ROOT = path.resolve(__dirname, '..');
const html = fs.readFileSync(path.join(ROOT, 'index.html'), 'utf8');
const ids = new Set([...html.matchAll(/\bid="([^"]+)"/g)].map(m => m[1]));

class ClassList {
  constructor() { this.set = new Set(); }
  add(...names) { names.forEach(n => this.set.add(n)); }
  remove(...names) { names.forEach(n => this.set.delete(n)); }
  toggle(name, force) {
    const on = force === undefined ? !this.set.has(name) : !!force;
    if (on) this.set.add(name); else this.set.delete(name);
    return on;
  }
  contains(name) { return this.set.has(name); }
  get length() { return this.set.size; }
}

class FakeElement {
  constructor(tag = 'div', id = '') {
    this.tagName = String(tag || 'div').toUpperCase();
    this.nodeType = 1;
    this.id = id || '';
    this.children = [];
    this.dataset = {};
    this.style = { setProperty() {}, removeProperty() {}, getPropertyValue() { return ''; } };
    this.classList = new ClassList();
    this.listeners = new Map();
    this.attributes = {};
    this.value = '';
    this.textContent = '';
    this.innerHTML = '';
    this.hidden = false;
    this.disabled = false;
    this.checked = false;
    this.readOnly = false;
    this.files = null;
    this.parentNode = null;
    this.offsetWidth = 100;
    this.offsetHeight = 30;
    this.clientWidth = 1000;
    this.clientHeight = 600;
    this.scrollTop = 0;
    this.scrollHeight = 1000;
  }
  addEventListener(type, handler) {
    if (!this.listeners.has(type)) this.listeners.set(type, []);
    this.listeners.get(type).push(handler);
  }
  removeEventListener(type, handler) {
    const list = this.listeners.get(type);
    if (list) this.listeners.set(type, list.filter(fn => fn !== handler));
  }
  dispatchEvent(event) {
    if (!event || !event.type) throw new Error('bad event');
    event.target = event.target || this;
    event.currentTarget = this;
    event.preventDefault = event.preventDefault || (() => {});
    event.stopPropagation = event.stopPropagation || (() => {});
    for (const handler of [...(this.listeners.get(event.type) || [])]) handler.call(this, event);
    return true;
  }
  click() { this.dispatchEvent({ type: 'click', target: this }); }
  focus() {}
  blur() {}
  select() {}
  scrollIntoView() {}
  setAttribute(name, value) { this.attributes[name] = String(value); if (name === 'hidden') this.hidden = true; }
  getAttribute(name) { return Object.prototype.hasOwnProperty.call(this.attributes, name) ? this.attributes[name] : null; }
  removeAttribute(name) { delete this.attributes[name]; if (name === 'hidden') this.hidden = false; }
  appendChild(child) { if (child && typeof child === 'object') { child.parentNode = this; this.children.push(child); } return child; }
  append(...nodes) { nodes.forEach(n => this.appendChild(n)); }
  insertBefore(child, ref) {
    if (child && typeof child === 'object') { child.parentNode = this; const i = this.children.indexOf(ref); if (i >= 0) this.children.splice(i, 0, child); else this.children.unshift(child); }
    return child;
  }
  replaceChildren(...nodes) { this.children.forEach(c => { if (c) c.parentNode = null; }); this.children = []; nodes.forEach(n => this.appendChild(n)); }
  remove() { if (this.parentNode) { const i = this.parentNode.children.indexOf(this); if (i >= 0) this.parentNode.children.splice(i, 1); } }
  querySelector() { return new FakeElement('div'); }
  querySelectorAll() { return []; }
  closest() { return null; }
  contains(node) { return node === this; }
  getBoundingClientRect() { return { left: 0, top: 0, right: 100, bottom: 30, width: 100, height: 30 }; }
  getContext() { return null; }
  get firstChild() { return this.children[0] || null; }
  get lastChild() { return this.children[this.children.length - 1] || null; }
  get firstElementChild() { return this.children[0] || null; }
  get nextElementSibling() { return null; }
  get scrollWidth() { return this.clientWidth; }
}

const byId = new Map();
function getById(id) {
  if (!ids.has(id)) return null;
  if (!byId.has(id)) byId.set(id, new FakeElement('div', id));
  return byId.get(id);
}
const selectorStubs = new Map();
function selectorStub(sel) {
  if (!selectorStubs.has(sel)) selectorStubs.set(sel, new FakeElement('div', `sel:${sel}`));
  return selectorStubs.get(sel);
}

const documentElement = new FakeElement('html');
const body = new FakeElement('body');
const documentStub = {
  hidden: false,
  visibilityState: 'visible',
  title: '',
  documentElement,
  body,
  head: new FakeElement('head'),
  activeElement: null,
  getElementById: getById,
  querySelector: sel => selectorStub(sel),
  querySelectorAll: () => [],
  createElement: tag => new FakeElement(tag),
  createTextNode: text => ({ nodeType: 3, textContent: String(text) }),
  addEventListener() {},
  removeEventListener() {},
  execCommand() { return true; },
  fonts: null
};

const storage = new Map();
const localStorageStub = {
  getItem: key => (storage.has(key) ? storage.get(key) : null),
  setItem: (key, value) => { storage.set(key, String(value)); },
  removeItem: key => { storage.delete(key); },
  clear: () => storage.clear()
};

const windowListeners = new Map();
const sandbox = {
  console,
  URL,
  URLSearchParams,
  setTimeout,
  clearTimeout,
  setInterval,
  clearInterval,
  setImmediate,
  queueMicrotask,
  document: documentStub,
  localStorage: localStorageStub,
  navigator: { userAgent: 'smoke' },
  location: { href: 'file:///index.html', origin: 'file://' },
  innerWidth: 1280,
  innerHeight: 720,
  devicePixelRatio: 1,
  fetch: async () => { throw new Error('unexpected fetch in smoke'); },
  addEventListener(type, handler) { if (!windowListeners.has(type)) windowListeners.set(type, []); windowListeners.get(type).push(handler); },
  removeEventListener() {},
  dispatchEvent(event) { for (const fn of windowListeners.get(event.type) || []) fn(event); return true; },
  requestAnimationFrame(cb) { cb(0); return 1; },
  cancelAnimationFrame() {},
  getComputedStyle: () => ({ getPropertyValue: () => '320' }),
  matchMedia: () => ({ matches: false, addEventListener() {}, addListener() {} }),
  EventSource: class { constructor(url) { this.url = url; } addEventListener() {} close() {} }
};
sandbox.window = sandbox;
sandbox.self = sandbox;
sandbox.globalThis = sandbox;

const context = vm.createContext(sandbox);
function run(code, filename) { return new vm.Script(code, { filename }).runInContext(context); }

const scripts = [];
{
  const re = /<script(?:\s+src="([^"]+)")?>([\s\S]*?)<\/script>/g;
  let m;
  while ((m = re.exec(html))) scripts.push({ src: m[1], code: m[2] });
}
const mainScript = scripts.find(s => !s.src && s.code.includes('createApiClient, isNetworkError } = window.CollabNote.api'));
if (!mainScript) throw new Error('main script not found');

run(fs.readFileSync(path.join(ROOT, 'demo-mode.js'), 'utf8'), 'demo-mode.js');
run(fs.readFileSync(path.join(ROOT, 'frontend/js/api.js'), 'utf8'), 'api.js');
run(fs.readFileSync(path.join(ROOT, 'frontend/js/events.js'), 'utf8'), 'events.js');
run(fs.readFileSync(path.join(ROOT, 'frontend/js/notes.js'), 'utf8'), 'notes.js');

(async () => {
  run(mainScript.code, 'index-main.js');
  await new Promise(r => setTimeout(r, 20));
  assert.equal(getById('authScreen').style.display, 'block', 'auth screen should be visible initially');
  console.log('ok init: auth screen visible');
  console.log('  authDemo listeners:', (getById('authDemo').listeners.get('click') || []).length);

  // 进入演示模式
  getById('authDemo').click();
  await new Promise(r => setTimeout(r, 800));
  assert.equal(sandbox.DemoMode.enabled, true, 'demo should be enabled');
  console.log('ok demo enabled; noteList children =', getById('noteList').children.length, '; title =', JSON.stringify(getById('noteTitleInput').value));
  assert.ok(getById('noteList').children.length > 0, 'demo notes should render');
  const firstTitle = getById('noteTitleInput').value;
  assert.ok(firstTitle.length > 0);

  // 编辑标题并等待自动保存
  const before = await vm.runInContext("window.DemoMode.request('/api/notes')", context);
  const activeId = getById('noteList').children[0].dataset.id;
  getById('noteTitleInput').value = 'P3-11 smoke title ' + Date.now();
  getById('noteTitleInput').dispatchEvent({ type: 'input', target: getById('noteTitleInput') });
  await new Promise(r => setTimeout(r, 700));
  const afterTitle = await vm.runInContext("window.DemoMode.request('/api/notes')", context);
  const savedTitle = afterTitle.find(n => String(n.id) === String(activeId))?.title;
  console.log('  note title after save:', JSON.stringify(savedTitle));
  assert.equal(savedTitle, getById('noteTitleInput').value, 'title should be saved through demo branch');

  // 编辑内容并等待自动保存
  getById('noteContent').innerHTML = '<p>P3-11 smoke content</p>';
  getById('noteContent').dispatchEvent({ type: 'input', target: getById('noteContent') });
  await new Promise(r => setTimeout(r, 1800));
  const afterContent = await vm.runInContext("window.DemoMode.request('/api/notes')", context);
  const savedContent = afterContent.find(n => String(n.id) === String(activeId))?.content;
  console.log('  note content after save:', JSON.stringify(savedContent));
  assert.equal(savedContent, '<p>P3-11 smoke content</p>');
  console.log('  sync status text:', JSON.stringify(getById('syncStatusText').textContent));
  assert.equal(getById('syncStatusText').textContent, '已同步');

  // pagehide：未修改的页面退出不得发送 PUT（避免覆盖其他客户端的新数据）
  const requestLog = [];
  const originalDemoRequest = sandbox.DemoMode.request;
  sandbox.DemoMode.request = function (p, options) {
    requestLog.push({ path: p, method: (options && options.method) || 'GET' });
    return originalDemoRequest.call(this, p, options);
  };
  const putCount = () => requestLog.filter(r => r.method === 'PUT' && r.path === `/api/notes/${activeId}`).length;
  const beforePut = putCount();
  sandbox.dispatchEvent({ type: 'pagehide', persisted: false });
  await new Promise(r => setTimeout(r, 150));
  assert.equal(putCount(), beforePut, 'clean pagehide must not PUT');
  console.log('ok pagehide clean: no PUT');

  // pagehide：有最后一次待保存修改时，退出前必须把它送出去（demo 分支）
  getById('noteContent').innerHTML = '<p>pending via pagehide</p>';
  getById('noteContent').dispatchEvent({ type: 'input', target: getById('noteContent') });
  sandbox.dispatchEvent({ type: 'pagehide', persisted: false });
  await new Promise(r => setTimeout(r, 450));
  const afterPagehide = await vm.runInContext("window.DemoMode.request('/api/notes')", context);
  const pagehideSaved = afterPagehide.find(n => String(n.id) === String(activeId));
  assert.equal(pagehideSaved.content, '<p>pending via pagehide</p>');
  assert.ok(putCount() > beforePut, 'dirty pagehide should send PUT');
  console.log('ok pagehide dirty: last pending edit saved before exit');

  // 登出
  getById('logoutBtn').click();
  await new Promise(r => setTimeout(r, 600));
  assert.equal(sandbox.DemoMode.enabled, false, 'demo should be left on logout');
  assert.equal(getById('authScreen').style.display, 'block', 'auth screen after logout');
  assert.equal(getById('noteList').children.length, 0, 'note list cleared after logout');
  console.log('ok logout: demo disabled, auth screen shown, notes cleared');

  console.log('SMOKE OK');
  process.exit(0);
})().catch(err => { console.error('SMOKE FAILED'); console.error(err && err.stack || err); process.exit(1); });
