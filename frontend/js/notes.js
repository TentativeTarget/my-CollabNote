/*
 * CollabNote 前端筆記儲存／同步模組（P3-11）
 *
 * 由 index.html 載入，掛在 window.CollabNote.notes。
 * 把原本散在頁面腳本裡的「筆記保存」邏輯集中到這裡：
 *   - 350ms 防抖自動保存與關窗前的 keepalive 保存
 *   - 「伺服器已確認內容／標題」基線（lastSyncedContent / lastSyncedTitle）與未同步判斷
 *   - 別人更新時：未編輯直接套用、正在編輯只提示（pendingRemoteNotes）
 *   - 重連補拉清單時合併遠端資料，保留正在編輯的本地內容
 *   - 重連補拉的單飛（single-flight）與登出後的世代（generation）防護
 *   - 退出前僅在有未保存修改時 keepalive 保存：未修改的頁面不會用舊內容覆蓋新資料
 *
 * 頁面狀態（notesData / activeId）與 DOM 由 index.html 透過 getter/setter 與 hooks 注入，
 * 模組不直接讀 window 狀態，方便用 Node 測試；demo 分支仍先於真後端判斷。
 * 對外保留的舊介面（window.__apiRequest / window.__financeBridge）仍在 index.html。
 */
(function (root, factory) {
    'use strict';
    const notes = factory();
    if (typeof module === 'object' && module.exports) module.exports = notes;
    if (root) {
        root.CollabNote = root.CollabNote || {};
        root.CollabNote.notes = notes;
    }
})(typeof globalThis !== 'undefined' ? globalThis : this, function () {
    'use strict';

    const DEFAULT_SAVE_DELAY_MS = 350;

    function fallbackIsNetworkError(error) {
        return !!error && (error.name === 'TypeError' || error.message === 'fetch failed');
    }

    /**
     * @param {object} options
     * @param {(path: string, options?: object, attempts?: number) => Promise<any>} options.apiRequest
     * @param {() => Array<object>} options.getNotes     notesData（同一個陣列實例）
     * @param {() => any} options.getActiveId
     * @param {(id: any) => void} options.setActiveId
     * @param {() => string|null} [options.getToken]
     * @param {() => string} [options.getBaseUrl]
     * @param {() => boolean} [options.isDemoEnabled]
     * @param {(path: string, options?: object) => Promise<any>} [options.demoRequest]
     * @param {(url: string, init?: object) => Promise<any>} [options.fetchImpl]
     * @param {(error: Error) => boolean} [options.isNetworkError]
     * @param {object} [options.hooks] 見下方 hook 名稱
     * @param {number} [options.saveDelayMs]
     */
    function createNotesSync(options) {
        const config = options || {};
        const apiRequest = config.apiRequest;
        const getNotes = typeof config.getNotes === 'function' ? config.getNotes : () => [];
        const getActiveId = typeof config.getActiveId === 'function' ? config.getActiveId : () => undefined;
        const setActiveId = typeof config.setActiveId === 'function' ? config.setActiveId : () => {};
        const getToken = typeof config.getToken === 'function' ? config.getToken : () => null;
        const getBaseUrl = typeof config.getBaseUrl === 'function' ? config.getBaseUrl : () => '';
        const isDemoEnabled = typeof config.isDemoEnabled === 'function' ? config.isDemoEnabled : () => false;
        const demoRequest = typeof config.demoRequest === 'function'
            ? config.demoRequest
            : () => Promise.reject(new Error('演示模式尚未載入'));
        const fetchImpl = typeof config.fetchImpl === 'function'
            ? config.fetchImpl
            : (typeof fetch === 'function' ? fetch : null);
        const isNetworkError = typeof config.isNetworkError === 'function'
            ? config.isNetworkError
            : fallbackIsNetworkError;
        const hooks = config.hooks || {};
        const saveDelayMs = Number.isFinite(config.saveDelayMs) ? config.saveDelayMs : DEFAULT_SAVE_DELAY_MS;

        // 伺服器已確認的內容，用來判斷編輯區是否有尚未同步的本地修改
        const lastSyncedContent = new Map();
        // 標題也記已同步基線：只用內容判斷會漏掉「只改標題」的退出前保存
        const lastSyncedTitle = new Map();
        // 別人更新了、但本地正在編輯而暫不覆蓋的版本
        const pendingRemoteNotes = new Map();
        let saveTimer = null;
        let savePending = false;
        // 每次 reset()（登出／切換伺服器／離開頁面）遞增；舊的非同步回應不可再寫入狀態
        let generation = 0;
        let syncInFlight = null;
        let syncQueued = false;

        function callHook(name, ...args) {
            const fn = hooks[name];
            if (typeof fn === 'function') return fn(...args);
            return undefined;
        }

        function findNote(id) {
            return getNotes().find(item => item.id === id);
        }

        function isDirty(id) {
            const local = findNote(id);
            if (!local) return false;
            return local.content !== lastSyncedContent.get(id);
        }

        // 是否有「尚未存到伺服器」的本地修改（標題或內容）。
        // 主要供退出前的 keepalive 保存判斷；isDirty 仍維持原本只比內容的衝突判斷語意。
        function hasUnsavedChanges(id) {
            const local = findNote(id);
            if (!local) return false;
            const contentChanged = local.content !== lastSyncedContent.get(id);
            const titleChanged = (local.title ?? '') !== (lastSyncedTitle.get(id) ?? '');
            return contentChanged || titleChanged;
        }

        // 記下「伺服器已確認」的內容與標題基線
        function rememberSynced(note) {
            if (!note) return;
            lastSyncedContent.set(note.id, note.content);
            lastSyncedTitle.set(note.id, note.title ?? '');
        }

        // 新建筆記的 POST 回應確認後，把伺服器那第一次存下的內容記為已同步基線
        // （之後若使用者已再編輯，內容／標題不同仍會被判定為待保存修改）。
        function markSynced(note) {
            rememberSynced(note);
        }

        function isSavePending() {
            return savePending;
        }

        function hasPending(id) {
            return pendingRemoteNotes.has(id);
        }

        function getPending(id) {
            return pendingRemoteNotes.get(id);
        }

        // 切換筆記時取用「別人已更新」的版本：只有本地不是脏的才可直接採用
        function takePending(id) {
            const pending = pendingRemoteNotes.get(id);
            if (!pending || isDirty(id)) return null;
            pendingRemoteNotes.delete(id);
            rememberSynced(pending);
            return pending;
        }

        function clearPending() {
            pendingRemoteNotes.clear();
        }

        function forget(id) {
            lastSyncedContent.delete(id);
            lastSyncedTitle.delete(id);
            pendingRemoteNotes.delete(id);
            callHook('onRemoteBadge');
        }

        // 登出／切換伺服器／真正離開頁面：取消待儲存的防抖計時器，作廢所有在途回應
        function reset() {
            generation += 1;
            if (saveTimer !== null) {
                clearTimeout(saveTimer);
                saveTimer = null;
            }
            savePending = false;
            lastSyncedContent.clear();
            lastSyncedTitle.clear();
            pendingRemoteNotes.clear();
            syncInFlight = null;
            syncQueued = false;
        }

        // ─── 自動儲存（350ms 防抖）───
        function saveActive() {
            const data = findNote(getActiveId());
            if (!data || data.canEdit === false) return;
            callHook('onDirty');
            if (saveTimer !== null) clearTimeout(saveTimer);
            saveTimer = setTimeout(() => {
                saveTimer = null;
                if (!hasUnsavedChanges(data.id)) {
                    // 內容／標題已改回與伺服器一致：不送 PUT，直接恢復已同步狀態
                    callHook('onSaveSettled');
                    return;
                }
                const gen = generation;
                savePending = true;
                callHook('onSaving');
                const payload = { title: data.title, content: data.content };
                Promise.resolve()
                    .then(() => apiRequest(`/api/notes/${data.id}`, {
                        method: 'PUT',
                        body: JSON.stringify(payload)
                    }))
                    .then(() => {
                        if (gen !== generation) return;
                        rememberSynced({ id: data.id, title: payload.title, content: payload.content });
                        callHook('onServerConnected');
                        callHook('onSaveSettled');
                    })
                    .catch(error => {
                        if (gen !== generation) return;
                        if (isNetworkError(error)) {
                            callHook('onServerDisconnected');
                        } else {
                            callHook('onSaveSettled');
                        }
                        // 權限被移除時，這篇筆記已經不該留在清單裡
                        if (error && error.status === 403) callHook('onForbidden');
                        console.error('筆記儲存失敗', error);
                    })
                    .finally(() => {
                        if (gen === generation) savePending = false;
                    });
            }, saveDelayMs);
        }

        // 關窗前／重新整理前：keepalive 送出最後一次內容。
        // 注意：這裡原本漏帶 Authorization，真後端會回 401 導致最後一筆修改遺失；
        // 提取時補上 Bearer token（demo 分支不變，仍走 DemoMode 記憶體庫）。
        // 只有「真的有未保存修改」才送 PUT：未修改的頁面退出時，不能用舊內容
        // 覆蓋其他客戶端剛剛保存的新資料。
        function saveActiveImmediately() {
            const data = findNote(getActiveId());
            if (!data || data.canEdit === false) return;
            if (!hasUnsavedChanges(data.id)) {
                if (saveTimer !== null) {
                    clearTimeout(saveTimer);
                    saveTimer = null;
                }
                return;
            }
            const payload = { title: data.title, content: data.content };
            if (saveTimer !== null) {
                clearTimeout(saveTimer);
                saveTimer = null;
            }
            if (isDemoEnabled()) {
                // 演示模式：寫回記憶體庫，不要拿 demo 的 id 去碰真後端
                Promise.resolve(demoRequest(`/api/notes/${data.id}`, {
                    method: 'PUT',
                    body: JSON.stringify(payload)
                })).catch(error => console.error('關閉前儲存失敗', error));
                return;
            }
            if (typeof fetchImpl !== 'function') return;
            const headers = { 'Content-Type': 'application/json' };
            const token = getToken();
            if (token) headers.Authorization = `Bearer ${token}`;
            const gen = generation;
            fetchImpl(`${getBaseUrl()}/api/notes/${data.id}`, {
                method: 'PUT',
                headers,
                body: JSON.stringify(payload),
                keepalive: true
            }).then(() => {
                if (gen !== generation) return;
                rememberSynced({ id: data.id, title: payload.title, content: payload.content });
            }).catch(error => console.error('關閉前儲存失敗', error));
        }

        // ─── 遠端變更套用 ───
        function applyRemoteNote(remote) {
            if (!remote) return;
            const local = findNote(remote.id);
            if (!local) return;
            local.title = remote.title;
            local.content = remote.content;
            local.time = remote.time ?? local.time;
            local.tag = remote.tag ?? local.tag;
            local.tagStyle = remote.tagStyle ?? local.tagStyle;
            rememberSynced(remote);
            pendingRemoteNotes.delete(remote.id);
            if (remote.id === getActiveId()) {
                callHook('onRemoteAppliedToEditor', remote);
            }
            callHook('onNoteRowUpdated', local);
            callHook('onRemoteBadge');
        }

        function handleRemoteCreated() {
            // 直接向伺服器重抓清單，避免本地推測順序
            return syncFromServer();
        }

        function handleRemoteUpdate(remote) {
            if (!remote || !findNote(remote.id)) {
                syncFromServer();
                return;
            }
            if (remote.id !== getActiveId()) {
                applyRemoteNote(remote);
                return;
            }
            if (isDirty(remote.id)) {
                // 使用者正在編輯：先不覆蓋，改用提示讓他自己決定
                pendingRemoteNotes.set(remote.id, remote);
                callHook('onRemoteBadge');
                return;
            }
            applyRemoteNote(remote);
        }

        function handleRemoteDeleted(noteId) {
            const notes = getNotes();
            const index = notes.findIndex(item => item.id === noteId);
            if (index >= 0) notes.splice(index, 1);
            callHook('onNoteRowRemoved', noteId);
            lastSyncedContent.delete(noteId);
            lastSyncedTitle.delete(noteId);
            pendingRemoteNotes.delete(noteId);
            if (getActiveId() === noteId) {
                const nextId = notes[0]?.id;
                setActiveId(nextId);
                if (nextId !== undefined) callHook('onSwitchNote', nextId);
                else callHook('onShowEmptyEditor');
            }
            callHook('onRemoteBadge');
        }

        // 合併伺服器清單：保留正在編輯的本地內容，之後仍會存回伺服器
        function mergeFromServer(serverNotes) {
            const notes = getNotes();
            const activeId = getActiveId();
            const localActive = notes.find(item => item.id === activeId);
            const keepLocal = localActive ? isDirty(localActive.id) : false;
            const localContent = localActive?.content;
            const localTitle = localActive?.title;

            notes.splice(0, notes.length, ...serverNotes);
            serverNotes.forEach(item => rememberSynced(item));

            const activeRemote = serverNotes.find(item => item.id === activeId);
            if (activeRemote && keepLocal) {
                activeRemote.content = localContent;
                activeRemote.title = localTitle;
            }
            callHook('onRenderNoteList');
            if (activeRemote) {
                callHook('onSwitchNote', activeId);
            } else {
                const nextId = serverNotes[0]?.id;
                setActiveId(nextId);
                if (nextId !== undefined) callHook('onSwitchNote', nextId);
                else callHook('onShowEmptyEditor');
            }
            callHook('onRemoteBadge');
        }

        // 初次載入／重新登入：以伺服器清單為準，選中第一篇
        function replaceFromServer(serverNotes) {
            const notes = getNotes();
            notes.splice(0, notes.length, ...serverNotes);
            serverNotes.forEach(note => rememberSynced(note));
            pendingRemoteNotes.clear();
            callHook('onRenderNoteList');
            const nextId = serverNotes[0]?.id;
            setActiveId(nextId);
            if (nextId !== undefined) callHook('onSwitchNote', nextId);
            else callHook('onShowEmptyEditor');
            callHook('onRemoteBadge');
        }

        // 重連後補拉清單：同一時間只送一次；期間若又收到需要補拉的通知，結束後再補一次。
        // 若期間登出（generation 改變）或 token 已清空，回應直接丟棄。
        function syncFromServer() {
            if (!getToken()) return Promise.resolve();
            if (syncInFlight) {
                syncQueued = true;
                return syncInFlight;
            }
            const gen = generation;
            let requestPromise;
            try {
                // apiRequest 呼叫當刻就發起（與原 syncNotesFromServer 一致），
                // 單飛窗口因此從「呼叫 syncFromServer」這一刻開始生效。
                requestPromise = Promise.resolve(apiRequest('/api/notes'));
            } catch (error) {
                requestPromise = Promise.reject(error);
            }
            let current = null;
            current = requestPromise
                .then(serverNotes => {
                    if (gen !== generation || !getToken()) return;
                    mergeFromServer(serverNotes);
                })
                .catch(error => {
                    if (gen === generation) console.error('即時同步失敗', error);
                })
                .finally(() => {
                    // 已經 reset（登出／切換伺服器）的舊請求，不可碰新世代的單飛狀態
                    if (gen !== generation) return undefined;
                    if (syncInFlight === current) syncInFlight = null;
                    if (syncQueued) {
                        syncQueued = false;
                        if (getToken()) return syncFromServer();
                    }
                    return undefined;
                });
            syncInFlight = current;
            return current;
        }

        return {
            isDirty,
            hasUnsavedChanges,
            markSynced,
            isSavePending,
            hasPending,
            getPending,
            takePending,
            clearPending,
            forget,
            reset,
            saveActive,
            saveActiveImmediately,
            applyRemoteNote,
            handleRemoteCreated,
            handleRemoteUpdate,
            handleRemoteDeleted,
            mergeFromServer,
            replaceFromServer,
            syncFromServer
        };
    }

    return { createNotesSync, DEFAULT_SAVE_DELAY_MS };
});
