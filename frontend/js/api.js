/*
 * CollabNote 前端請求模組（P3-11）
 *
 * 由 index.html 載入，掛在 window.CollabNote.api。
 * 這一層只負責「送出請求」：伺服器地址正規化、Authorization 注入、演示模式替身、
 * 網路錯誤重試與連線狀態回報。頁面的登入狀態與 DOM 不在這裡。
 *
 * 舊的 window.__apiRequest / window.__financeBridge 由 index.html 保留，
 * 待金融模組（P3-12）改成顯式注入請求介面後再移除。
 */
(function (root, factory) {
    'use strict';
    const api = factory(root);
    if (typeof module === 'object' && module.exports) module.exports = api;
    if (root) {
        root.CollabNote = root.CollabNote || {};
        root.CollabNote.api = api;
    }
})(typeof globalThis !== 'undefined' ? globalThis : this, function (root) {
    'use strict';

    // 與提取前的頁面內 apiRequest 預設值一致：網路錯誤最多嘗試 8 次。
    const DEFAULT_ATTEMPTS = 8;
    const RETRY_DELAY_MS = 100;

    // 解析使用者輸入的伺服器地址，允許省略 http:// 與結尾斜線
    function normalizeServerUrl(raw) {
        const value = String(raw ?? '').trim();
        if (!value) return '';
        const withScheme = /^[a-z][a-z0-9+.-]*:\/\//i.test(value) ? value : `http://${value}`;
        try {
            const parsed = new URL(withScheme);
            if (parsed.protocol !== 'http:' && parsed.protocol !== 'https:') return '';
            if (!parsed.hostname) return '';
            const path = parsed.pathname.replace(/\/+$/, '');
            return `${parsed.origin}${path}`;
        } catch (error) {
            return '';
        }
    }

    // 與提取前的判斷式一致（fetch 的網路失敗在各執行環境下是 TypeError 或 "fetch failed"）
    function isNetworkError(error) {
        return !!error && (error.name === 'TypeError' || error.message === 'fetch failed');
    }

    function wait(ms) {
        return new Promise(resolve => setTimeout(resolve, ms));
    }

    /**
     * 建立一個請求函式。頁面狀態透過 getter 注入，每次呼叫時才讀取，
     * 因此登出、切換伺服器或重新登入後不需要重建 client。
     *
     * @param {object} options
     * @param {() => string} options.getBaseUrl        目前伺服器地址
     * @param {() => string|null} options.getToken     目前登入 token
     * @param {() => boolean} [options.isDemoEnabled]  是否為演示模式
     * @param {(path: string, options?: object) => Promise<any>} [options.demoRequest] 演示模式替身
     * @param {Function} [options.fetchImpl]           可注入的 fetch（測試用）
     * @param {(error: Error) => void} [options.onNetworkError]    網路錯誤時（含將重試的請求）
     * @param {(error: Error) => void} [options.onConnectionError] 重試耗盡時
     * @param {number} [options.attempts]              網路錯誤最多嘗試次數
     * @param {number} [options.retryDelayMs]          重試間隔
     */
    function createApiClient(options) {
        const config = options || {};
        const getBaseUrl = typeof config.getBaseUrl === 'function' ? config.getBaseUrl : () => '';
        const getToken = typeof config.getToken === 'function' ? config.getToken : () => null;
        const isDemoEnabled = typeof config.isDemoEnabled === 'function' ? config.isDemoEnabled : () => false;
        const demoRequest = typeof config.demoRequest === 'function'
            ? config.demoRequest
            : () => Promise.reject(new Error('演示模式尚未載入'));
        const fetchImpl = typeof config.fetchImpl === 'function'
            ? config.fetchImpl
            : (root && typeof root.fetch === 'function' ? root.fetch.bind(root) : null);
        const onNetworkError = typeof config.onNetworkError === 'function' ? config.onNetworkError : () => {};
        const onConnectionError = typeof config.onConnectionError === 'function' ? config.onConnectionError : () => {};
        const maxAttempts = Number.isFinite(config.attempts) ? config.attempts : DEFAULT_ATTEMPTS;
        const retryDelayMs = Number.isFinite(config.retryDelayMs) ? config.retryDelayMs : RETRY_DELAY_MS;

        async function request(path, requestOptions = {}, attempts = maxAttempts) {
            if (isDemoEnabled()) {
                // 演示模式：不碰真後端，轉給 DemoMode.request
                return demoRequest(path, requestOptions);
            }
            try {
                const requestHeaders = {
                    'Content-Type': 'application/json',
                    ...(requestOptions.headers || {})
                };
                const token = getToken();
                if (token) requestHeaders.Authorization = `Bearer ${token}`;
                const response = await fetchImpl(`${getBaseUrl()}${path}`, {
                    ...requestOptions,
                    headers: requestHeaders
                });
                if (!response.ok) {
                    const error = new Error(`API ${response.status}`);
                    error.status = response.status;
                    throw error;
                }
                return response.json();
            } catch (error) {
                const networkError = isNetworkError(error);
                if (networkError) {
                    onNetworkError(error);
                }
                if (attempts <= 1 || !networkError) {
                    if (networkError) onConnectionError(error);
                    throw error;
                }
                await wait(retryDelayMs);
                // 重試時重新讀取 baseUrl/token（與原 apiRequest 的閉包行為一致）
                return request(path, requestOptions, attempts - 1);
            }
        }

        return { request };
    }

    return {
        normalizeServerUrl,
        isNetworkError,
        createApiClient,
        DEFAULT_ATTEMPTS,
        RETRY_DELAY_MS
    };
});
