/*
 * CollabNote 前端即時事件模組（P3-11）
 *
 * 由 index.html 載入，掛在 window.CollabNote.events。
 * 負責 SSE（EventSource）的訂閱生命週期：
 *   - 任何時候最多只有一條 EventSource；start() 會先關閉上一條，避免重複訂閱。
 *   - 同一個 EventSource 自動重連成功（open 再次觸發）時只呼叫一次 onReconnect 補資料。
 *   - stop() 會 close 連線、作廢舊實例仍在排隊的回呼，之後不再呼叫 onEvent。
 *
 * 後端 SSE 不帶事件 id，無法可靠辨識「重播」；因此這裡不做內容級去重：
 * 相同內容的 ledger-changed、A→B→A 的筆記更新都是合法的獨立事件，必須照常交給頁面。
 * 頁面的處理（合併清單、套用遠端內容、刷新賬本）本身就是幂等的。
 *
 * 這個模組不解析事件語意；event 物件原樣交給 onEvent（頁面的 handleRealtimeEvent）。
 */
(function (root, factory) {
    'use strict';
    const events = factory();
    if (typeof module === 'object' && module.exports) module.exports = events;
    if (root) {
        root.CollabNote = root.CollabNote || {};
        root.CollabNote.events = events;
    }
})(typeof globalThis !== 'undefined' ? globalThis : this, function () {
    'use strict';

    /**
     * @param {object} options
     * @param {() => string} options.getUrl        建立 EventSource 時才組 URL（token 可能是後來的）
     * @param {(event: object) => void} options.onEvent
     * @param {() => void} [options.onReconnect]   斷線後重新 open 時呼叫（補拉漏掉的資料）
     * @param {(error?: any) => void} [options.onError]
     * @param {Function} [options.EventSourceImpl] 可注入的 EventSource（測試用）
     */
    function createRealtimeStream(options) {
        const config = options || {};
        const getUrl = typeof config.getUrl === 'function' ? config.getUrl : () => '';
        const onEvent = typeof config.onEvent === 'function' ? config.onEvent : () => {};
        const onReconnect = typeof config.onReconnect === 'function' ? config.onReconnect : () => {};
        const onError = typeof config.onError === 'function' ? config.onError : () => {};
        const EventSourceImpl = config.EventSourceImpl
            || (typeof EventSource !== 'undefined' ? EventSource : null);

        let source = null;
        let active = false;
        let openedOnce = false;
        let reconnectCount = 0;
        let receivedCount = 0;

        function start() {
            // 單一實例：重入時先關舊的，舊實例之後的任何回呼都會被 isCurrent 擋掉
            stop();
            if (typeof EventSourceImpl !== 'function') return false;
            let url = '';
            try {
                url = getUrl();
            } catch (error) {
                onError(error);
                return false;
            }
            if (!url) return false;

            let instance;
            try {
                instance = new EventSourceImpl(url);
            } catch (error) {
                onError(error);
                return false;
            }
            active = true;
            openedOnce = false;
            source = instance;

            // 只有「目前這條、且尚未 stop」的實例才有資格把事件交給頁面。
            const isCurrent = () => active && source === instance;

            instance.addEventListener('open', function () {
                if (!isCurrent()) return;
                if (openedOnce) {
                    // 同一條 EventSource 的自動重連成功：請頁面補回斷線期間的變更
                    reconnectCount += 1;
                    onReconnect();
                }
                openedOnce = true;
            });
            instance.addEventListener('message', function (message) {
                if (!isCurrent()) return;
                const raw = message && typeof message.data === 'string' ? message.data : '';
                let event;
                try {
                    event = JSON.parse(raw);
                } catch (error) {
                    return;
                }
                if (!event || typeof event.type !== 'string') return;
                receivedCount += 1;
                onEvent(event);
            });
            instance.addEventListener('error', function (error) {
                if (!isCurrent()) return;
                onError(error);
            });
            return true;
        }

        function stop() {
            active = false;
            const instance = source;
            source = null;
            if (instance) {
                try {
                    instance.close();
                } catch (error) {
                    // 關閉舊連線失敗不影響清理流程
                }
            }
            openedOnce = false;
        }

        function getStats() {
            return {
                active,
                openedOnce,
                reconnects: reconnectCount,
                received: receivedCount
            };
        }

        return { start, stop, isActive: () => active, getStats };
    }

    return { createRealtimeStream };
});
