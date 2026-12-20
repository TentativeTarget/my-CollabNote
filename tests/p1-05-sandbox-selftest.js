#!/usr/bin/env node
/*
 * P1-05 開發啟動沙箱回歸自檢
 *
 *   node tests/p1-05-sandbox-selftest.js
 *   npm run test:p1-05
 *
 * 用真實 `npm start`（start-frontend.js → electron .）啟動，userData 指向 mkdtemp
 * 臨時目錄，COLLABNOTE_API_URL 指向 127.0.0.1 的臨時模擬後端；不讀寫既有 userData、
 * 不連正式後端。外鏈只在主進程 shell.openExternal 邊界替換，不呼叫系統瀏覽器。
 * 測試探針只在測試進程的 CDP 連線與臨時 userData 中，不改 preload、不進正式頁面。
 */
'use strict'

const assert = require('node:assert/strict')
const { spawn, execFileSync } = require('node:child_process')
const fs = require('node:fs')
const http = require('node:http')
const net = require('node:net')
const os = require('node:os')
const path = require('node:path')

const ROOT = path.resolve(__dirname, '..')
const sleep = ms => new Promise(resolve => setTimeout(resolve, ms))
let checks = 0

function pass(label) {
  checks += 1
  console.log(`  ok  ${label}`)
}

async function waitFor(label, probe, timeoutMs = 20000, intervalMs = 150) {
  const deadline = Date.now() + timeoutMs
  let lastError
  while (Date.now() < deadline) {
    try {
      const value = await probe()
      if (value) return value
    } catch (error) {
      lastError = error
    }
    await sleep(intervalMs)
  }
  throw new Error(`逾時：${label}${lastError ? `（${lastError.message}）` : ''}`)
}

function freePort() {
  return new Promise((resolve, reject) => {
    const server = net.createServer()
    server.once('error', reject)
    server.listen(0, '127.0.0.1', () => {
      const port = server.address().port
      server.close(() => resolve(port))
    })
  })
}

function getJson(url) {
  return new Promise((resolve, reject) => {
    const req = http.get(url, res => {
      let body = ''
      res.setEncoding('utf8')
      res.on('data', chunk => { body += chunk })
      res.on('end', () => {
        try { resolve(JSON.parse(body)) } catch (error) { reject(error) }
      })
    })
    req.on('error', reject)
    req.setTimeout(2000, () => req.destroy(new Error('timeout')))
  })
}

// 最小 CDP 客戶端（Node 22+ 內建 WebSocket）
function connectCdp(webSocketDebuggerUrl) {
  return new Promise((resolve, reject) => {
    const ws = new WebSocket(webSocketDebuggerUrl)
    let nextId = 0
    const pending = new Map()
    const handlers = new Map()
    ws.addEventListener('message', event => {
      const message = JSON.parse(event.data)
      if (message.id && pending.has(message.id)) {
        const { done, fail } = pending.get(message.id)
        pending.delete(message.id)
        if (message.error) fail(new Error(message.error.message))
        else done(message.result)
        return
      }
      for (const handler of handlers.get(message.method) || []) handler(message.params)
    })
    ws.addEventListener('error', () => reject(new Error('CDP WebSocket 連線失敗')))
    ws.addEventListener('open', () => resolve({
      send(method, params = {}) {
        return new Promise((done, fail) => {
          const id = ++nextId
          pending.set(id, { done, fail })
          ws.send(JSON.stringify({ id, method, params }))
        })
      },
      on(method, handler) {
        if (!handlers.has(method)) handlers.set(method, [])
        handlers.get(method).push(handler)
      },
      close() { try { ws.close() } catch {} }
    }))
  })
}

function waitEvent(client, method, timeoutMs = 15000) {
  return new Promise((resolve, reject) => {
    const timer = setTimeout(() => reject(new Error(`逾時：等待 ${method}`)), timeoutMs)
    client.on(method, params => { clearTimeout(timer); resolve(params) })
  })
}

function evalError(response) {
  const details = response.exceptionDetails
  if (!details) return null
  return details.exception?.description || details.text || '未知求值錯誤'
}

async function pageEval(app, expression) {
  const response = await app.page.send('Runtime.evaluate', { expression, returnByValue: true, awaitPromise: true })
  const error = evalError(response)
  if (error) throw new Error(`頁面求值失敗：${error}`)
  return response.result.value
}

async function pageJson(app, expression) {
  return JSON.parse(await pageEval(app, expression))
}

// 主進程 inspector 沒有全域 require；在執行中的 main 模組上取 electron 模組
const electronExpr = "(process.mainModule ? process.mainModule.require('electron') : process.getBuiltinModule('module').createRequire(process.cwd() + '/p1-05-inspector.js')('electron'))"

async function mainEval(app, expression) {
  const response = await app.main.send('Runtime.evaluate', { expression, returnByValue: true, awaitPromise: true })
  const error = evalError(response)
  if (error) throw new Error(`主進程求值失敗：${error}`)
  return response.result.value
}

function launchApp(profile, { userDataDir, mockUrl, inspectPort, cdpPort }) {
  const env = { ...process.env }
  for (const key of Object.keys(env)) if (key.startsWith('COLLABNOTE_')) delete env[key]
  delete env.ELECTRON_RUN_AS_NODE
  env.COLLABNOTE_API_URL = mockUrl

  const npm = process.platform === 'win32' ? 'npm.cmd' : 'npm'
  const args = [
    'start', '--',
    `--profile=${profile}`,
    `--user-data-dir=${userDataDir}`,
    `--remote-debugging-port=${cdpPort}`,
    `--inspect=${inspectPort}`
  ]
  const child = spawn(npm, args, {
    cwd: ROOT,
    env,
    stdio: ['ignore', 'pipe', 'pipe'],
    detached: process.platform !== 'win32',
    windowsHide: true
  })
  let output = ''
  const collect = chunk => { output = (output + chunk).slice(-8000) }
  child.stdout.on('data', collect)
  child.stderr.on('data', collect)
  return { profile, child, getOutput: () => output }
}

function waitExit(child, timeoutMs) {
  return new Promise(resolve => {
    if (child.exitCode !== null || child.signalCode !== null) return resolve(true)
    let timer
    const finish = value => { clearTimeout(timer); resolve(value) }
    timer = setTimeout(() => finish(false), timeoutMs)
    child.once('exit', () => finish(true))
  })
}

async function attach(app, userDataDir) {
  const target = await waitFor(`${app.profile} 的頁面 CDP`, async () => {
    const list = await getJson(`http://127.0.0.1:${app.cdpPort}/json/list`)
    return list.find(item => item.type === 'page' && item.url.endsWith('/index.html')) || null
  }, 30000)
  app.page = await connectCdp(target.webSocketDebuggerUrl)
  app.scripts = []
  app.page.on('Debugger.scriptParsed', script => app.scripts.push(script))
  await app.page.send('Runtime.enable')
  await app.page.send('Page.enable')
  await app.page.send('Debugger.enable')

  const mainTarget = await waitFor(`${app.profile} 的主進程 inspector`, async () => {
    const list = await getJson(`http://127.0.0.1:${app.inspectPort}/json/list`)
    return list.find(item => item.webSocketDebuggerUrl) || null
  }, 15000)
  app.main = await connectCdp(mainTarget.webSocketDebuggerUrl)

  await waitFor(`${app.profile} 的 preload 橋接`, async () => {
    const state = await pageJson(app, "JSON.stringify({ ready: document.readyState, api: typeof window.collabNoteApi })")
    return state.ready === 'complete' && state.api === 'object'
  }, 20000)

  const userDataPath = await mainEval(app, `${electronExpr}.app.getPath('userData')`)
  assert.equal(userDataPath, path.join(userDataDir, 'profiles', app.profile), 'userData 必須位於臨時目錄的設定檔子目錄')
  app.userDataPath = userDataPath
}

async function auditSandbox(app) {
  const state = JSON.parse(await mainEval(app, `(() => {
    const electron = ${electronExpr}
    const windows = electron.BrowserWindow.getAllWindows()
    return JSON.stringify({
      noSandboxFlag: process.argv.includes('--no-sandbox'),
      metrics: electron.app.getAppMetrics().map(m => ({ pid: m.pid, type: m.type, sandboxed: m.sandboxed === true })),
      preferences: windows.map(w => {
        const p = w.webContents.getLastWebPreferences()
        return { sandbox: p.sandbox, contextIsolation: p.contextIsolation, nodeIntegration: p.nodeIntegration }
      }),
      titles: windows.map(w => w.getTitle())
    })
  })()`))

  assert.equal(state.noSandboxFlag, false, '主進程 argv 不應含 --no-sandbox')
  assert.deepEqual(state.preferences, [{ sandbox: true, contextIsolation: true, nodeIntegration: false }])
  assert.deepEqual(state.titles, [`CollabNote — ${app.profile}`])
  const renderers = state.metrics.filter(metric => metric.type === 'Tab' || metric.type === 'Renderer')
  assert.equal(renderers.length, 1, '應有一個渲染程序')
  assert.equal(renderers[0].sandboxed, true, 'app.getAppMetrics() 應回報渲染程序在 OS 層沙箱中')

  if (process.platform !== 'win32') {
    const command = execFileSync('ps', ['-p', String(renderers[0].pid), '-o', 'command='], { encoding: 'utf8' })
    assert.ok(command.includes('--enable-sandbox'), '渲染程序命令列應含 --enable-sandbox')
    assert.ok(!command.includes('--no-sandbox'), '渲染程序命令列不應含 --no-sandbox')
  }
  pass(`真實 npm start 沙箱：argv 無 --no-sandbox；OS sandboxed=true；webPreferences 顯式三項`)
}

// 在 preload 的執行環境中暫停一次（CDP breakpoint + reload），直接讀 process.sandboxed
async function auditPreloadWorld(app) {
  const script = [...app.scripts].reverse().find(item => item.url.endsWith('/preload.js'))
  assert.ok(script, 'CDP 應看得到真實 preload.js')
  const { scriptSource } = await app.page.send('Debugger.getScriptSource', { scriptId: script.scriptId })
  const lineNumber = scriptSource.split('\n').findIndex(line => line.includes('contextBridge.exposeInMainWorld'))
  assert.ok(lineNumber >= 0, 'preload 應呼叫 contextBridge.exposeInMainWorld')

  const { breakpointId } = await app.page.send('Debugger.setBreakpointByUrl', { url: script.url, lineNumber, columnNumber: 0 })
  const pausedPromise = waitEvent(app.page, 'Debugger.paused', 15000)
  await app.page.send('Page.reload', { ignoreCache: true })
  const paused = await pausedPromise
  const frame = paused.callFrames.find(item => item.url.endsWith('/preload.js')) || paused.callFrames[0]

  const response = await app.page.send('Debugger.evaluateOnCallFrame', {
    callFrameId: frame.callFrameId,
    expression: `JSON.stringify({
      sandboxed: process.sandboxed === true,
      processType: process.type,
      profileArgs: process.argv.filter(item => item.startsWith('--collabnote-profile=')),
      envBaseUrl: process.env.COLLABNOTE_API_URL || '',
      hasNodeBuffer: typeof Buffer !== 'undefined'
    })`,
    returnByValue: true
  })
  const error = evalError(response)
  await app.page.send('Debugger.resume')
  await app.page.send('Debugger.removeBreakpoint', { breakpointId })
  if (error) throw new Error(`preload 求值失敗：${error}`)

  const preload = JSON.parse(response.result.value)
  assert.equal(preload.sandboxed, true, '沙箱化 preload 中 process.sandboxed 應為 true')
  assert.equal(preload.processType, 'renderer')
  assert.deepEqual(preload.profileArgs, [`--collabnote-profile=${app.profile}`])
  assert.equal(preload.envBaseUrl, app.mockUrl)
  assert.equal(preload.hasNodeBuffer, false, '沙箱化 preload 不應有 Node Buffer')

  await waitFor(`${app.profile} reload 後橋接`, async () => {
    const state = await pageJson(app, "JSON.stringify({ ready: document.readyState, api: typeof window.collabNoteApi })")
    return state.ready === 'complete' && state.api === 'object'
  }, 15000)
  pass(`preload 實際執行環境：process.sandboxed=true，type=renderer，argv/env 仍可讀`)
}

async function auditPageWorld(app) {
  const state = await pageJson(app, `JSON.stringify({
    processType: typeof window.process,
    requireType: typeof window.require,
    moduleType: typeof window.module,
    bufferType: typeof window.Buffer,
    globalType: typeof window.global,
    bridgeKeys: Object.keys(window.collabNoteApi || {}).sort(),
    credentialKeys: Object.keys((window.collabNoteApi || {}).credentials || {}).sort(),
    profileName: window.collabNoteApi && window.collabNoteApi.profileName,
    baseUrl: window.collabNoteApi && window.collabNoteApi.baseUrl,
    hasEnvBaseUrl: window.collabNoteApi && window.collabNoteApi.hasEnvBaseUrl,
    hasTestProbe: Object.prototype.hasOwnProperty.call(window.collabNoteApi || {}, 'sandboxed') || typeof window.__p1_05_probe !== 'undefined'
  })`)

  for (const key of ['processType', 'requireType', 'moduleType', 'bufferType', 'globalType']) {
    assert.equal(state[key], 'undefined', `頁面主世界不應有 ${key}`)
  }
  assert.deepEqual(state.bridgeKeys, ['baseUrl', 'credentials', 'hasEnvBaseUrl', 'openExternal', 'profileName'])
  assert.deepEqual(state.credentialKeys, ['load', 'remove', 'save'])
  assert.equal(state.profileName, app.profile)
  assert.equal(state.baseUrl, app.mockUrl)
  assert.equal(state.hasEnvBaseUrl, true)
  assert.equal(state.hasTestProbe, false, '正式頁面不應有測試探針欄位')
  pass(`頁面主世界無 Node（process/require/module/Buffer/global），橋接鍵與 profile/env 正確且無測試探針`)
}

async function credentialsLoad(app) {
  return pageJson(app, 'window.collabNoteApi.credentials.load().then(map => JSON.stringify(map))')
}

async function credentialsRemove(app, username) {
  return pageEval(app, `window.collabNoteApi.credentials.remove(${JSON.stringify(username)})`)
}

const credentialFile = app => path.join(app.userDataPath, 'collabnote-credentials.json')

async function testCredentials(app, username, password) {
  const initial = await credentialsLoad(app)
  assert.deepEqual(initial, {}, '臨時設定檔初始不應有已存憑據')

  const saved = await pageEval(app, `window.collabNoteApi.credentials.save(${JSON.stringify(username)}, ${JSON.stringify(password)})`)
  assert.equal(saved, true, 'credentials.save 應回傳 true')
  assert.deepEqual(await credentialsLoad(app), { [username]: password })

  const raw = fs.readFileSync(credentialFile(app), 'utf8')
  assert.ok(!raw.includes(password), '密碼不得以明文落盤')
  const store = JSON.parse(raw)
  assert.deepEqual(Object.keys(store), [username])
  assert.ok(typeof store[username] === 'string' && store[username].length > 20, '落盤值應為 safeStorage 加密後的 base64')
  if (process.platform !== 'win32') assert.equal(fs.statSync(credentialFile(app)).mode & 0o777, 0o600, '憑據檔權限應為 0600')

  const removed = await credentialsRemove(app, username)
  assert.equal(removed, true, 'credentials.remove 應回傳 true')
  assert.deepEqual(await credentialsLoad(app), {}, '移除後不應再讀到憑據')
  assert.equal(await credentialsRemove(app, username), true, '重複移除應為 no-op 且成功')
  assert.deepEqual(JSON.parse(fs.readFileSync(credentialFile(app), 'utf8')), {})
}

async function testExternalBoundary(app) {
  const patch = JSON.parse(await mainEval(app, `(() => {
    const { shell } = ${electronExpr}
    globalThis.__p1_05_openExternal = { calls: [], original: shell.openExternal }
    shell.openExternal = async url => { globalThis.__p1_05_openExternal.calls.push(String(url)); return true }
    return JSON.stringify({
      replaced: shell.openExternal !== globalThis.__p1_05_openExternal.original,
      marker: String(shell.openExternal).includes('__p1_05_openExternal')
    })
  })()`))
  assert.equal(patch.replaced, true)
  assert.equal(patch.marker, true)

  try {
    const validUrl = 'https://example.invalid/p1-05-bridge?ok=1'
    const allowed = await pageEval(app, `window.collabNoteApi.openExternal(${JSON.stringify(validUrl)})`)
    assert.equal(allowed, true, '合法 https 外鏈應回傳 true')

    // 走真實 DOM 點擊處理器：noteContent 的 a[href] click → collabNoteApi.openExternal
    const domUrl = 'https://example.invalid/p1-05-dom?ok=1'
    await pageEval(app, `(() => {
      const link = document.createElement('a')
      link.href = ${JSON.stringify(domUrl)}
      link.textContent = 'p1-05'
      const host = document.getElementById('noteContent')
      host.appendChild(link)
      try { link.click() } finally { link.remove() }
      return true
    })()`)
    await waitFor('DOM 外鏈呼叫送達主進程', async () => {
      const calls = JSON.parse(await mainEval(app, 'JSON.stringify(globalThis.__p1_05_openExternal.calls)'))
      return calls.length >= 2 ? calls : null
    }, 5000)

    for (const url of ['file:///etc/passwd', 'javascript:alert(1)', 'ftp://example.invalid/x']) {
      const result = await pageEval(app, `window.collabNoteApi.openExternal(${JSON.stringify(url)})`)
      assert.equal(result, false, `非 http(s) 外鏈應被拒絕：${url}`)
    }
    await sleep(200)
    const calls = JSON.parse(await mainEval(app, 'JSON.stringify(globalThis.__p1_05_openExternal.calls)'))
    assert.deepEqual(calls, [validUrl, domUrl], '只有合法 http(s) 外鏈可到達 shell.openExternal，且各一次')
  } finally {
    await mainEval(app, `(() => {
      const { shell } = ${electronExpr}
      shell.openExternal = globalThis.__p1_05_openExternal.original
      delete globalThis.__p1_05_openExternal
      return true
    })()`)
  }
  pass(`外鏈：bridge 與 DOM 連結路徑各 1 次合法 https 到 shell.openExternal（已替身，未開瀏覽器）；非法 scheme 全拒`)
}

async function stopApp(app) {
  if (!app) return
  if (app.page) app.page.close()
  if (app.main) {
    try {
      // 先讓 app.quit() 收到回應再關 inspector：連線仍在時 Electron 會停在
      // "Waiting for the debugger to disconnect..."，不會立即退出。
      const quit = app.main.send('Runtime.evaluate', { expression: `${electronExpr}.app.quit(); 'quitting'`, returnByValue: true }).catch(() => null)
      await Promise.race([quit, sleep(2000)])
    } catch {}
    app.main.close()
  }
  let exited = await waitExit(app.child, 8000)
  if (!exited) {
    try {
      if (process.platform === 'win32') spawn('taskkill', ['/pid', String(app.child.pid), '/t', '/f'], { stdio: 'ignore' })
      else process.kill(-app.child.pid, 'SIGTERM')
    } catch {}
    exited = await waitExit(app.child, 3000)
    if (!exited) {
      try {
        if (process.platform === 'win32') spawn('taskkill', ['/pid', String(app.child.pid), '/t', '/f'], { stdio: 'ignore' })
        else process.kill(-app.child.pid, 'SIGKILL')
      } catch {}
      await waitExit(app.child, 2000)
    }
  }
  assert.ok(app.child.exitCode === 0, `${app.profile} 應正常退出（code=${app.child.exitCode}, signal=${app.child.signalCode}）`)
}

async function main() {
  const tmpRoot = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), 'collabnote-p1-05-')))
  const userDataDir = path.join(tmpRoot, 'userdata')
  fs.mkdirSync(userDataDir, { recursive: true })
  const apps = []
  let server = null
  let succeeded = false

  try {
    console.log(`P1-05 沙箱自檢（臨時 userData：${userDataDir}）`)

    // 啟動入口靜態回歸：兩條開發啟動路徑都不得再帶 --no-sandbox
    const startSource = fs.readFileSync(path.join(ROOT, 'start-frontend.js'), 'utf8')
    assert.ok(!startSource.includes("'--no-sandbox'") && !startSource.includes('"--no-sandbox"'), 'start-frontend.js 不得再傳 --no-sandbox')
    const launcher = require(path.join(ROOT, 'launcher.js'))
    const launcherCommand = launcher.commandFor('frontend:p1-05-check')
    assert.ok(!launcherCommand.args.includes('--no-sandbox'), 'launcher.js 啟動參數不得含 --no-sandbox')
    assert.ok(launcherCommand.args.includes('--profile=p1-05-check'))
    pass('啟動入口：start-frontend.js 不再傳 --no-sandbox；launcher.js 命令參數亦無')

    // 127.0.0.1 臨時模擬後端（不接正式服務）
    const requests = []
    server = http.createServer((req, res) => {
      requests.push({ method: req.method, url: req.url })
      res.writeHead(200, { 'Content-Type': 'application/json; charset=utf-8' })
      res.end('{}')
    })
    await new Promise((resolve, reject) => {
      server.once('error', reject)
      server.listen(0, '127.0.0.1', resolve)
    })
    const mockUrl = `http://127.0.0.1:${server.address().port}`

    // 設定檔 A
    const alphaOptions = { userDataDir, mockUrl, inspectPort: await freePort(), cdpPort: await freePort() }
    const alpha = { ...launchApp('p1-05-alpha', alphaOptions), ...alphaOptions }
    apps.push(alpha)
    await attach(alpha, userDataDir)
    await auditSandbox(alpha)
    await auditPreloadWorld(alpha)
    await auditPageWorld(alpha)

    // 儲存／讀取／刪除登入資訊（合成帳密）
    await testCredentials(alpha, 'p1-05-alpha-user', 'synthetic-P1-05-password-A')
    pass('登入資訊：save → load → remove → load；safeStorage 密文落盤（0600、無明文）；重複移除成功')

    // 再存一次，讓 A 在 B 開啟期間保有憑據，用於核對多設定檔隔離
    assert.equal(await pageEval(alpha, "window.collabNoteApi.credentials.save('p1-05-alpha-user', 'synthetic-P1-05-password-A')"), true)

    // 第二個設定檔窗口（與 A 同時開啟，共用臨時 userData 根、不同 profiles 子目錄）
    const betaOptions = { userDataDir, mockUrl, inspectPort: await freePort(), cdpPort: await freePort() }
    const beta = { ...launchApp('p1-05-beta', betaOptions), ...betaOptions }
    apps.push(beta)
    await attach(beta, userDataDir)
    await auditSandbox(beta)
    await auditPreloadWorld(beta)
    await auditPageWorld(beta)

    // 多設定檔隔離：A、B 同時存在，各自憑據互不可見
    assert.deepEqual(await credentialsLoad(beta), {}, 'B 初始不得讀到 A 的憑據')
    assert.equal(await pageEval(beta, "window.collabNoteApi.credentials.save('p1-05-beta-user', 'synthetic-P1-05-password-B')"), true)
    assert.deepEqual(await credentialsLoad(beta), { 'p1-05-beta-user': 'synthetic-P1-05-password-B' })
    assert.deepEqual(await credentialsLoad(alpha), { 'p1-05-alpha-user': 'synthetic-P1-05-password-A' }, 'A 不應讀到 B 的憑據')
    assert.notEqual(alpha.userDataPath, beta.userDataPath)
    assert.ok(fs.existsSync(credentialFile(alpha)) && fs.existsSync(credentialFile(beta)))
    assert.equal(await credentialsRemove(beta, 'p1-05-beta-user'), true)
    assert.deepEqual(await credentialsLoad(beta), {})
    assert.deepEqual(await credentialsLoad(alpha), { 'p1-05-alpha-user': 'synthetic-P1-05-password-A' })
    assert.equal(await credentialsRemove(alpha, 'p1-05-alpha-user'), true)
    assert.deepEqual(await credentialsLoad(alpha), {})
    pass('多配置窗口：A/B 同時開啟、各自 userData/profiles 與憑據互相隔離，標題各帶設定檔名')

    await testExternalBoundary(alpha)

    // 退出並確認沒有殘留舊 userData 的測試進程
    await stopApp(beta)
    await stopApp(alpha)
    if (process.platform !== 'win32') {
      const ps = execFileSync('ps', ['-axo', 'pid,command'], { encoding: 'utf8' })
      const leftovers = ps.split('\n').filter(line => line.includes(userDataDir))
      assert.deepEqual(leftovers, [], '退出後不應有使用此臨時 userData 的殘留進程')
    }
    pass(`退出：A/B 正常碼 0 結束，無殘留進程；127.0.0.1 模擬後端共 ${requests.length} 筆請求`)

    succeeded = true
  } catch (error) {
    console.error('\nFAIL:', error && error.stack ? error.stack : error)
    for (const app of apps) {
      console.error(`--- ${app.profile} 輸出尾段 ---\n${app.getOutput().slice(-3000)}`)
    }
    process.exitCode = 1
  } finally {
    for (const app of apps) {
      if (app.child.exitCode === null && app.child.signalCode === null) {
        try { await stopApp(app) } catch (error) { console.error('清理app失敗:', error.message) }
      } else {
        if (app.page) app.page.close()
        if (app.main) app.main.close()
      }
    }
    if (server) await new Promise(resolve => server.close(resolve))
    try {
      if (tmpRoot.startsWith(fs.realpathSync(os.tmpdir()) + path.sep)) fs.rmSync(tmpRoot, { recursive: true, force: true })
      console.log(`  · 已清理臨時 userData：${tmpRoot}`)
    } catch (error) {
      console.error('清理臨時 userData 失敗:', error.message)
      process.exitCode = 1
    }
  }

  if (succeeded) console.log(`\nP1-05 沙箱自檢通過（${checks} 項）`)
  else console.error('\nP1-05 沙箱自檢失敗')
}

main().catch(error => {
  console.error(error && error.stack ? error.stack : error)
  process.exitCode = 1
})
