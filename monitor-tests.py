#!/usr/bin/env python3
"""CollabNote 功能測試監控器：單一檔案就能把整套後端功能測試跑完。

這是趣味性質的自檢工具，會隨專案一起版本控管；正式產品流程不需要它。
執行時會把 server.py、database.py、ledger_service.py 複製到暫存目錄，強制以 JSON 儲存開一個臨時後端，
不繼承父行程的資料庫設定或 PYTHONPATH，所有測試資料都只寫進該暫存目錄，
再依序跑過註冊、登入、個人資料、筆記、權限、好友、在線狀態、即時事件、
圖片上傳、監控端點與資料落地等測試；畫面沿用 monitor.py 的終端監視器風格。

用法：
    python3 monitor-tests.py                 # 自動挑空閒埠，開臨時後端跑全套
    python3 monitor-tests.py --port 8899     # 指定臨時後端的連接埠（已占用會拒絕啟動）
    python3 monitor-tests.py --url http://127.0.0.1:8765   # 測現成的後端（會寫入它的資料）
    python3 monitor-tests.py --plain         # 不用全螢幕，逐行輸出（非互動終端會自動使用）
    python3 monitor-tests.py --only 權限     # 只跑名稱符合關鍵字的測試
    python3 monitor-tests.py --skip 資料落地 # 跳過符合關鍵字的測試
    python3 monitor-tests.py --list          # 列出所有測試
    python3 monitor-tests.py --keep          # 保留暫存目錄以便檢查

按鍵：
    q 離開    p 暫停／跟隨    c 清空日誌    a 精簡模式（只看問題）
    ↑↓ 捲動   PgUp／PgDn 翻頁   Home／End 跳到最舊／最新

測試案例有先後依賴（共用同一組測試帳號與筆記），因此固定照註冊順序執行。
"""

import argparse
import base64
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
from collections import deque
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
SERVER_SCRIPT = SCRIPT_DIR / "server.py"
DEFAULT_TITLE = "CollabNote 功能測試監控"

# 沿用監控器的畫面工具（顏色、寬度計算、裁切）；真的找不到 monitor.py 時退回純文字輸出
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))
try:
    import monitor as monitor_mod
except Exception:  # pragma: no cover - 只有檔案被搬走時才會發生
    monitor_mod = None


class Response:
    """簡化版的 HTTP 回應：狀態碼、原始內容與標頭。"""

    def __init__(self, status, body, headers):
        self.status = status
        self.body = body
        self.headers = headers

    @property
    def data(self):
        """任何型別的 JSON 內容；/api/notes 這類端點回傳的是陣列。"""
        try:
            return json.loads(self.body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return None

    @property
    def json(self):
        payload = self.data
        return payload if isinstance(payload, dict) else {}

    @property
    def text(self):
        return self.body.decode("utf-8", "replace")

    def check_status(self, expected, label):
        check(self.status == expected,
              "%s：預期 HTTP %s，實際 %s（%s）" % (label, expected, self.status, self.text[:120]))


def http_request(base_url, method, path, token=None, json_body=None, raw=None,
                 content_type=None, timeout=10.0):
    """送一個 HTTP 請求；4xx／5xx 不丟例外，直接回傳狀態碼讓測試自己判斷。"""
    headers = {}
    data = None
    if json_body is not None:
        data = json.dumps(json_body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    elif raw is not None:
        data = raw
        if content_type:
            headers["Content-Type"] = content_type
    if token:
        headers["Authorization"] = "Bearer " + token
    request = urllib.request.Request(base_url + path, data=data, headers=headers, method=method)
    # 一律直連，避免系統或沙箱的代理設定影響本機測試
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(request, timeout=timeout) as response:
            return Response(response.status, response.read(), dict(response.headers))
    except urllib.error.HTTPError as error:
        return Response(error.code, error.read(), dict(error.headers))


class EventStream:
    """用原始 socket 讀 Server-Sent Events，讓測試可以等待特定事件。

    這裡刻意不用 urllib：urllib 的 HTTPResponse 是緩衝式讀取，關閉連線時
    會卡在阻塞中的 readline（最久要等伺服器 15 秒的心跳），改用 socket 自己
    讀行並設短逾時，才能隨時乾淨地收線。
    """

    def __init__(self, base_url, path, token=None, timeout=10.0):
        parsed = urllib.parse.urlsplit(base_url)
        host = parsed.hostname or "127.0.0.1"
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        target = path
        if token:
            target += ("&" if "?" in target else "?") + "token=" + urllib.parse.quote(token)
        self.events = []
        self.error = ""
        self.status = 0
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._buffer = b""
        self.sock = socket.create_connection((host, port), timeout=timeout)
        lines = ["GET %s HTTP/1.1" % target, "Host: %s:%d" % (host, port),
                 "Accept: text/event-stream"]
        if token:
            lines.append("Authorization: Bearer " + token)
        self.sock.sendall(("\r\n".join(lines) + "\r\n\r\n").encode("utf-8"))
        self.status = self._read_headers()
        if self.status != 200:
            self.sock.close()
            raise urllib.error.HTTPError(base_url + path, self.status,
                                         "SSE 連線失敗", {}, None)
        self.sock.settimeout(0.5)
        self._thread = threading.Thread(target=self._read, daemon=True)
        self._thread.start()

    def _read_headers(self):
        """讀到標頭結束，回傳狀態碼；剩下的位元組留給事件解析。"""
        raw = b""
        while b"\r\n\r\n" not in raw:
            chunk = self.sock.recv(4096)
            if not chunk:
                break
            raw += chunk
        head, _, rest = raw.partition(b"\r\n\r\n")
        self._buffer = rest
        first = head.split(b"\r\n", 1)[0].decode("utf-8", "replace").split(" ")
        try:
            return int(first[1])
        except (IndexError, ValueError):
            return 0

    def _read(self):
        buffer = []
        while not self._stop.is_set():
            chunk = self._recv()
            if chunk is None:
                break
            self._buffer += chunk
            while b"\n" in self._buffer:
                raw_line, self._buffer = self._buffer.split(b"\n", 1)
                text = raw_line.decode("utf-8", "replace").rstrip("\r")
                if not text:
                    if buffer:
                        self._accept("\n".join(buffer))
                        buffer = []
                    continue
                if text.startswith(":"):
                    continue
                if text.startswith("data:"):
                    buffer.append(text[5:].strip())

    def _recv(self):
        try:
            chunk = self.sock.recv(4096)
        except socket.timeout:
            return b""
        except OSError as error:  # 連線被關閉時屬於正常收尾
            if not self._stop.is_set():
                self.error = "%s: %s" % (type(error).__name__, error)
            return None
        return chunk if chunk else None

    def _accept(self, payload):
        try:
            event = json.loads(payload)
        except json.JSONDecodeError:
            return
        with self._lock:
            self.events.append(event)

    def wait_for(self, predicate, timeout=8.0):
        """等待第一個符合條件的事件；逾時回傳 None。"""
        deadline = time.time() + timeout
        seen = 0
        while time.time() < deadline:
            with self._lock:
                events = list(self.events)
            for event in events[seen:]:
                if predicate(event):
                    return event
            seen = len(events)
            time.sleep(0.05)
        return None

    def close(self):
        self._stop.set()
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            self.sock.close()
        except OSError:
            pass
        self._thread.join(timeout=1.0)


class TestFailure(Exception):
    """測試失敗（預期內的斷言錯誤）。"""


class TestSkip(Exception):
    """測試略過（例如沒有本機資料目錄可檢查）。"""


def check(condition, message):
    if not condition:
        raise TestFailure(message)


# 測試帳號與素材
ALPHA = "tester_alpha"
BETA = "tester_beta"
GAMMA = "tester_gamma"
PASSWORD = "collabnote123"
# 64x64 純色 PNG，測試用；避免讓這支腳本依賴 Pillow
PNG_BYTES = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAEAAAABACAIAAAAlC+aJAAAAgElEQVR4nNXOQQ0AIBDAsDFdiMB/EIOIe5BV"
    "QdfdhzKJkziJkziJkziJkziJkziJkziJkziJkziJkziJkziJkziJkziJkziJkziJkziJkziJkziJkziJ"
    "kziJkziJkziJkziJkziJkziJkziJkziJkziJkziJkziJkziJkziJkzh/B6YeHKwB6EROGmMAAAAASUVORK5C"
    "YII="
)

TESTS = []


def test(suite_name, label):
    """把函式註冊成測試案例，保留定義順序（也是執行順序）。"""
    def decorator(func):
        TESTS.append((suite_name, label, func))
        return func
    return decorator


def group_tests(tests):
    """依套件名稱分組，維持第一次出現的順序。"""
    suites = []
    index = {}
    for suite_name, label, func in tests:
        if suite_name not in index:
            index[suite_name] = len(suites)
            suites.append((suite_name, []))
        suites[index[suite_name]][1].append((label, func))
    return suites


class World:
    """測試共用狀態：連線設定、登入 token 與測試過程中建立的物件。"""

    def __init__(self, base_url, tmp_dir=None):
        self.base_url = base_url.rstrip("/")
        self.tmp_dir = Path(tmp_dir) if tmp_dir else None
        self.accounts = {}
        self.note_id = None
        self.avatar_url = None
        self.uploaded_url = None

    def http(self, method, path, token=None, json_body=None, raw=None,
             content_type=None, timeout=10.0):
        return http_request(self.base_url, method, path, token=token, json_body=json_body,
                            raw=raw, content_type=content_type, timeout=timeout)

    def token(self, username):
        account = self.accounts.get(username)
        check(account is not None, "測試帳號 %s 尚未登入" % username)
        return account["token"]

    def note(self):
        """測試筆記的 id；被 --only 濾掉前置案例時給出清楚的錯誤訊息。"""
        check(self.note_id is not None,
              "這項測試需要先建立測試筆記，用 --only 篩選時請一併保留前面的測試套件")
        return self.note_id

    def open_stream(self, path, username=None):
        token = self.token(username) if username else None
        return EventStream(self.base_url, path, token=token)

    def require_tmp(self):
        if self.tmp_dir is None:
            raise TestSkip("連線現成後端時不檢查本機資料檔")
        return self.tmp_dir


# ────────────────────────────── 測試案例 ──────────────────────────────
# 註：擷取畫面用的檢查一律走 check()，失敗訊息會直接顯示在監控器右側。

@test("連線與健康", "健康檢查回應 ok")
def test_health(ctx):
    resp = ctx.http("GET", "/api/health")
    resp.check_status(200, "GET /api/health")
    check(resp.json.get("ok") is True, "健康檢查應回傳 {ok: true}")


@test("連線與健康", "未知路由回傳 404")
def test_unknown_route(ctx):
    resp = ctx.http("GET", "/api/no-such-route")
    resp.check_status(404, "未知路由")


@test("連線與健康", "未登入不能讀取身分")
def test_me_requires_login(ctx):
    resp = ctx.http("GET", "/api/auth/me")
    resp.check_status(401, "未登入讀取 /api/auth/me")


@test("註冊與登入", "拒絕過短的用戶名")
def test_rejects_short_username(ctx):
    resp = ctx.http("POST", "/api/auth/register", json_body={"username": "ab", "password": PASSWORD})
    resp.check_status(400, "註冊過短用戶名")


@test("註冊與登入", "拒絕過短的密碼")
def test_rejects_short_password(ctx):
    resp = ctx.http("POST", "/api/auth/register",
                    json_body={"username": "tester_weak", "password": "123"})
    resp.check_status(400, "註冊過短密碼")


@test("註冊與登入", "註冊三個測試帳號")
def test_registers_users(ctx):
    for name in (ALPHA, BETA, GAMMA):
        resp = ctx.http("POST", "/api/auth/register", json_body={"username": name, "password": PASSWORD})
        resp.check_status(201, "註冊 %s" % name)
        token = resp.json.get("token") or ""
        check(len(token) >= 20, "註冊 %s 應取得 token" % name)
        check(bool(resp.json.get("sid")), "註冊 %s 應取得 sid" % name)
        ctx.accounts[name] = {"token": token, "password": PASSWORD}


@test("註冊與登入", "拒絕重複註冊")
def test_rejects_duplicate(ctx):
    resp = ctx.http("POST", "/api/auth/register", json_body={"username": ALPHA, "password": PASSWORD})
    resp.check_status(409, "重複註冊同名帳號")


@test("註冊與登入", "拒絕錯誤密碼")
def test_rejects_wrong_password(ctx):
    resp = ctx.http("POST", "/api/auth/login",
                    json_body={"username": ALPHA, "password": "wrong-password"})
    resp.check_status(401, "錯誤密碼登入")


@test("註冊與登入", "重新登入取得新 session")
def test_login_returns_new_session(ctx):
    old_token = ctx.token(ALPHA)
    resp = ctx.http("POST", "/api/auth/login", json_body={"username": ALPHA, "password": PASSWORD})
    resp.check_status(200, "正確密碼登入")
    new_token = resp.json.get("token") or ""
    check(new_token and new_token != old_token, "重新登入應取得不同的 token")
    ctx.accounts[ALPHA]["token"] = new_token


@test("註冊與登入", "登入後可讀取身分")
def test_me_returns_identity(ctx):
    resp = ctx.http("GET", "/api/auth/me", token=ctx.token(ALPHA))
    resp.check_status(200, "已登入讀取 /api/auth/me")
    check(resp.json.get("username") == ALPHA, "me 應回傳目前使用者名稱")


@test("註冊與登入", "登出後 token 失效")
def test_logout_invalidates_token(ctx):
    login = ctx.http("POST", "/api/auth/login", json_body={"username": ALPHA, "password": PASSWORD})
    login.check_status(200, "登出測試用的登入")
    token = login.json.get("token") or ""
    resp = ctx.http("POST", "/api/auth/logout", token=token)
    resp.check_status(200, "登出")
    resp = ctx.http("GET", "/api/auth/me", token=token)
    resp.check_status(401, "登出後讀取身分")


@test("個人資料", "更新暱稱與頭銜")
def test_update_profile(ctx):
    resp = ctx.http("POST", "/api/auth/profile", token=ctx.token(BETA),
                    json_body={"displayName": "測試乙", "title": "資深筆記員"})
    resp.check_status(200, "更新個人資料")
    check(resp.json.get("displayName") == "測試乙", "暱稱應更新")
    check(resp.json.get("title") == "資深筆記員", "頭銜應更新")


@test("個人資料", "拒絕空暱稱")
def test_rejects_blank_display_name(ctx):
    resp = ctx.http("POST", "/api/auth/profile", token=ctx.token(BETA), json_body={"displayName": ""})
    resp.check_status(400, "空暱稱")


@test("個人資料", "拒絕過長頭銜")
def test_rejects_long_title(ctx):
    resp = ctx.http("POST", "/api/auth/profile", token=ctx.token(BETA), json_body={"title": "長" * 41})
    resp.check_status(400, "超過 40 字的頭銜")


@test("個人資料", "上傳頭像")
def test_uploads_avatar(ctx):
    payload = "data:image/png;base64," + base64.b64encode(PNG_BYTES).decode()
    resp = ctx.http("POST", "/api/auth/profile", token=ctx.token(BETA),
                    json_body={"displayName": "測試乙", "title": "資深筆記員", "avatarData": payload})
    resp.check_status(200, "上傳頭像")
    url = resp.json.get("avatarUrl")
    check(bool(url), "更新後應回傳 avatarUrl")
    ctx.avatar_url = url


@test("個人資料", "頭像以 JPEG 提供")
def test_avatar_is_jpeg(ctx):
    resp = ctx.http("GET", ctx.avatar_url)
    resp.check_status(200, "讀取頭像")
    check(resp.body[:2] == b"\xff\xd8", "頭像應被後端轉存為 JPEG")
    check("image/jpeg" in resp.headers.get("Content-Type", ""), "頭像 Content-Type 應為 image/jpeg")


@test("個人資料", "拒絕無效頭像")
def test_rejects_invalid_avatar(ctx):
    resp = ctx.http("POST", "/api/auth/profile", token=ctx.token(BETA),
                    json_body={"avatarData": "data:image/png;base64,QUJD"})
    resp.check_status(400, "無效的頭像資料")


@test("個人資料", "未登入不能改資料")
def test_profile_requires_login(ctx):
    resp = ctx.http("POST", "/api/auth/profile", json_body={"displayName": "匿名"})
    resp.check_status(401, "未登入更新個人資料")


@test("筆記 CRUD", "建立筆記")
def test_creates_note(ctx):
    resp = ctx.http("POST", "/api/notes", token=ctx.token(ALPHA),
                    json_body={"title": "監控器測試筆記", "content": "第一版內容"})
    resp.check_status(201, "建立筆記")
    note = resp.json
    check(isinstance(note.get("id"), int), "筆記應有整數 id")
    check(note.get("owner") == ALPHA, "建立者應被記錄為 owner")
    check(note.get("access") == "owner" and note.get("canEdit") and note.get("canManage"),
          "建立者應有完整權限")
    ctx.note_id = note["id"]


@test("筆記 CRUD", "清單包含自己的筆記")
def test_lists_own_note(ctx):
    resp = ctx.http("GET", "/api/notes", token=ctx.token(ALPHA))
    resp.check_status(200, "讀取筆記清單")
    check(any(item.get("id") == ctx.note_id for item in resp.data), "清單應包含剛建立的筆記")


@test("筆記 CRUD", "更新筆記內容")
def test_updates_note(ctx):
    resp = ctx.http("PUT", "/api/notes/%d" % ctx.note(), token=ctx.token(ALPHA),
                    json_body={"title": "監控器測試筆記（已更新）", "content": "第二版內容"})
    resp.check_status(200, "更新筆記")
    check(resp.json.get("title") == "監控器測試筆記（已更新）", "標題應更新")


@test("筆記 CRUD", "更新結果反映在清單")
def test_update_visible_in_list(ctx):
    resp = ctx.http("GET", "/api/notes", token=ctx.token(ALPHA))
    note = next((item for item in resp.data if item.get("id") == ctx.note_id), None)
    check(note is not None, "清單應仍包含這篇筆記")
    check(note.get("content") == "第二版內容", "內容應更新")


@test("筆記 CRUD", "拒絕更新不存在的筆記")
def test_update_missing_note(ctx):
    resp = ctx.http("PUT", "/api/notes/999999999", token=ctx.token(ALPHA), json_body={"title": "x"})
    resp.check_status(404, "更新不存在的筆記")


@test("筆記 CRUD", "刪除筆記")
def test_deletes_note(ctx):
    created = ctx.http("POST", "/api/notes", token=ctx.token(ALPHA), json_body={"title": "待刪除筆記"})
    created.check_status(201, "建立待刪除筆記")
    note_id = created.json.get("id")
    resp = ctx.http("DELETE", "/api/notes/%s" % note_id, token=ctx.token(ALPHA))
    resp.check_status(200, "刪除筆記")
    check(resp.json.get("deleted") == note_id, "回應應指出被刪除的筆記 id")
    resp = ctx.http("PUT", "/api/notes/%s" % note_id, token=ctx.token(ALPHA), json_body={"title": "x"})
    resp.check_status(404, "刪除後不應再更新得到")


@test("筆記 CRUD", "未登入不能建立筆記")
def test_create_requires_login(ctx):
    resp = ctx.http("POST", "/api/notes", json_body={"title": "匿名筆記"})
    resp.check_status(401, "未登入建立筆記")


@test("協作權限", "沒有權限者看不到筆記")
def test_stranger_cannot_see_note(ctx):
    resp = ctx.http("GET", "/api/notes", token=ctx.token(BETA))
    resp.check_status(200, "讀取筆記清單")
    check(all(item.get("id") != ctx.note_id for item in resp.data),
          "非協作者不應在清單看到這篇筆記")


@test("協作權限", "邀請可編輯的協作者")
def test_owner_invites_editor(ctx):
    resp = ctx.http("POST", "/api/notes/%d/members" % ctx.note(), token=ctx.token(ALPHA),
                    json_body={"username": BETA, "access": "edit"})
    resp.check_status(200, "邀請可編輯協作者")
    check(any(person["username"] == BETA and person["access"] == "edit"
              for person in resp.json.get("members", [])), "members 應包含這位編輯者")


@test("協作權限", "邀請只讀的協作者")
def test_owner_invites_viewer(ctx):
    resp = ctx.http("POST", "/api/notes/%d/members" % ctx.note(), token=ctx.token(ALPHA),
                    json_body={"username": GAMMA, "access": "view"})
    resp.check_status(200, "邀請只讀協作者")
    check(any(person["username"] == GAMMA and person["access"] == "view"
              for person in resp.json.get("viewers", [])), "viewers 應包含這位只讀者")


@test("協作權限", "編輯者看到可編輯筆記")
def test_editor_sees_editable_note(ctx):
    resp = ctx.http("GET", "/api/notes", token=ctx.token(BETA))
    note = next((item for item in resp.data if item.get("id") == ctx.note_id), None)
    check(note is not None, "協作者應能看到被邀請的筆記")
    check(note.get("access") == "edit" and note.get("canEdit") is True, "協作者應有編輯權")
    check(note.get("canManage") is False, "協作者不應能管理名單")


@test("協作權限", "只讀者看到唯讀筆記")
def test_viewer_sees_readonly_note(ctx):
    resp = ctx.http("GET", "/api/notes", token=ctx.token(GAMMA))
    note = next((item for item in resp.data if item.get("id") == ctx.note_id), None)
    check(note is not None, "只讀者應能看到被邀請的筆記")
    check(note.get("access") == "view" and note.get("canEdit") is False, "只讀者不應有編輯權")
    check(note.get("canManage") is False, "只讀者不應能管理名單")


@test("協作權限", "只讀者不能編輯")
def test_viewer_cannot_edit(ctx):
    resp = ctx.http("PUT", "/api/notes/%d" % ctx.note(), token=ctx.token(GAMMA),
                    json_body={"title": "不該被改掉的標題"})
    resp.check_status(403, "只讀者編輯筆記")


@test("協作權限", "編輯者可以編輯")
def test_editor_can_edit(ctx):
    resp = ctx.http("PUT", "/api/notes/%d" % ctx.note(), token=ctx.token(BETA),
                    json_body={"title": "協作者改的標題"})
    resp.check_status(200, "協作者編輯筆記")


@test("協作權限", "非建立者不能邀請")
def test_editor_cannot_invite(ctx):
    resp = ctx.http("POST", "/api/notes/%d/members" % ctx.note(), token=ctx.token(BETA),
                    json_body={"username": GAMMA, "access": "edit"})
    resp.check_status(403, "非建立者邀請協作")


@test("協作權限", "拒絕邀請不存在使用者")
def test_invite_unknown_user(ctx):
    resp = ctx.http("POST", "/api/notes/%d/members" % ctx.note(), token=ctx.token(ALPHA),
                    json_body={"username": "no_such_user_xyz", "access": "edit"})
    resp.check_status(404, "邀請不存在的使用者")


@test("協作權限", "拒絕邀請自己")
def test_invite_self(ctx):
    resp = ctx.http("POST", "/api/notes/%d/members" % ctx.note(), token=ctx.token(ALPHA),
                    json_body={"username": ALPHA, "access": "edit"})
    resp.check_status(400, "邀請建立者自己")


@test("協作權限", "拒絕重複邀請")
def test_invite_duplicate(ctx):
    resp = ctx.http("POST", "/api/notes/%d/members" % ctx.note(), token=ctx.token(ALPHA),
                    json_body={"username": BETA, "access": "edit"})
    resp.check_status(409, "重複邀請相同權限")


@test("協作權限", "協作名單內容正確")
def test_members_payload(ctx):
    resp = ctx.http("GET", "/api/notes/%d/members" % ctx.note(), token=ctx.token(ALPHA))
    resp.check_status(200, "讀取協作名單")
    body = resp.json
    check((body.get("owner") or {}).get("username") == ALPHA, "owner 應為建立者")
    check(body.get("canManage") is True, "建立者應能管理名單")
    check(any(person["username"] == BETA for person in body.get("members", [])),
          "members 應包含編輯者")
    check(any(person["username"] == GAMMA for person in body.get("viewers", [])),
          "viewers 應包含只讀者")


@test("協作權限", "調整權限時名單跟著換")
def test_switching_access(ctx):
    resp = ctx.http("POST", "/api/notes/%d/members" % ctx.note(), token=ctx.token(ALPHA),
                    json_body={"username": BETA, "access": "view"})
    resp.check_status(200, "把編輯者改為只讀")
    check(any(person["username"] == BETA for person in resp.json.get("viewers", [])),
          "調整後應出現在 viewers")
    check(all(person["username"] != BETA for person in resp.json.get("members", [])),
          "調整後不應留在 members")
    resp = ctx.http("PUT", "/api/notes/%d" % ctx.note(), token=ctx.token(BETA),
                    json_body={"title": "調整權限後不該成功"})
    resp.check_status(403, "被降為只讀後不能再編輯")


@test("協作權限", "非建立者不能刪除")
def test_non_owner_cannot_delete(ctx):
    resp = ctx.http("DELETE", "/api/notes/%d" % ctx.note(), token=ctx.token(GAMMA))
    resp.check_status(403, "非建立者刪除筆記")


@test("協作權限", "移除協作者後對方看不到")
def test_removes_collaborator(ctx):
    resp = ctx.http("DELETE", "/api/notes/%d/members/%s" % (ctx.note(), GAMMA), token=ctx.token(ALPHA))
    resp.check_status(200, "移除協作者")
    check(all(person["username"] != GAMMA for person in resp.json.get("viewers", [])),
          "viewers 不應再包含被移除的人")
    resp = ctx.http("GET", "/api/notes", token=ctx.token(GAMMA))
    check(all(item.get("id") != ctx.note_id for item in resp.data),
          "被移除後不應再看到這篇筆記")


@test("協作權限", "被移除後不能再寫入")
def test_removed_member_cannot_write(ctx):
    resp = ctx.http("PUT", "/api/notes/%d" % ctx.note(), token=ctx.token(GAMMA),
                    json_body={"title": "被移除後不該成功"})
    resp.check_status(403, "被移除的協作者編輯筆記")


@test("好友系統", "拒絕加自己為好友")
def test_cannot_add_self(ctx):
    resp = ctx.http("POST", "/api/friends", token=ctx.token(ALPHA), json_body={"username": ALPHA})
    resp.check_status(400, "加自己為好友")


@test("好友系統", "拒絕不存在的好友")
def test_cannot_add_unknown(ctx):
    resp = ctx.http("POST", "/api/friends", token=ctx.token(ALPHA), json_body={"username": "no_such_friend"})
    resp.check_status(404, "加不存在的使用者")


@test("好友系統", "發送好友邀請")
def test_sends_friend_request(ctx):
    resp = ctx.http("POST", "/api/friends", token=ctx.token(ALPHA), json_body={"username": BETA})
    resp.check_status(201, "發送好友邀請")
    check(resp.json.get("requested") == BETA, "回應應指出邀請對象")


@test("好友系統", "拒絕重複邀請")
def test_duplicate_friend_request(ctx):
    resp = ctx.http("POST", "/api/friends", token=ctx.token(ALPHA), json_body={"username": BETA})
    resp.check_status(409, "重複發送好友邀請")


@test("好友系統", "雙向邀請清單正確")
def test_incoming_and_outgoing(ctx):
    resp = ctx.http("GET", "/api/friends", token=ctx.token(BETA))
    resp.check_status(200, "讀取好友清單")
    check(any(person["username"] == ALPHA for person in resp.json.get("incomingRequests", [])),
          "受邀者應看到收到的邀請")
    resp = ctx.http("GET", "/api/friends", token=ctx.token(ALPHA))
    check(any(person["username"] == BETA for person in resp.json.get("outgoingRequests", [])),
          "邀請者應看到送出的邀請")


@test("好友系統", "接受好友邀請")
def test_accepts_friend_request(ctx):
    resp = ctx.http("POST", "/api/friends/requests/%s/accept" % ALPHA, token=ctx.token(BETA))
    resp.check_status(200, "接受好友邀請")
    check(resp.json.get("accepted") is True, "回應應表示已接受")


@test("好友系統", "好友關係是雙向的")
def test_friends_are_mutual(ctx):
    for name, other in ((ALPHA, BETA), (BETA, ALPHA)):
        resp = ctx.http("GET", "/api/friends", token=ctx.token(name))
        friend = next((person for person in resp.json.get("friends", []) if person["username"] == other), None)
        check(friend is not None, "%s 的好友清單應包含 %s" % (name, other))
        check(isinstance(friend.get("online"), bool), "好友資訊應附帶 online 狀態")


@test("好友系統", "不能重複接受邀請")
def test_accepting_twice_fails(ctx):
    resp = ctx.http("POST", "/api/friends/requests/%s/accept" % ALPHA, token=ctx.token(BETA))
    resp.check_status(404, "重複接受好友邀請")


@test("在線狀態", "沒有權限不能上報")
def test_presence_requires_permission(ctx):
    resp = ctx.http("POST", "/api/presence", token=ctx.token(GAMMA),
                    json_body={"noteId": ctx.note(), "mode": "viewing"})
    resp.check_status(403, "沒有權限者上報在線狀態")


@test("在線狀態", "拒絕無效的筆記 id")
def test_presence_invalid_note_id(ctx):
    resp = ctx.http("POST", "/api/presence", token=ctx.token(ALPHA),
                    json_body={"noteId": "abc", "mode": "viewing"})
    resp.check_status(400, "上報無效的筆記 id")


@test("在線狀態", "上報在線狀態")
def test_reports_presence(ctx):
    resp = ctx.http("POST", "/api/presence", token=ctx.token(ALPHA),
                    json_body={"noteId": ctx.note(), "mode": "editing"})
    resp.check_status(200, "上報在線狀態")
    check(any(person["username"] == ALPHA for person in resp.json.get("people", [])),
          "在線名單應包含自己")


@test("在線狀態", "好友看到對方在編輯")
def test_friend_sees_online_editor(ctx):
    resp = ctx.http("POST", "/api/presence", token=ctx.token(BETA),
                    json_body={"noteId": ctx.note(), "mode": "viewing"})
    resp.check_status(200, "好友上報在線狀態")
    person = next((item for item in resp.json.get("people", []) if item["username"] == ALPHA), None)
    check(person is not None, "好友應看到對方也在這篇筆記")
    check(person.get("mode") == "editing", "應顯示對方正在編輯")


@test("在線狀態", "離開筆記後清空名單")
def test_leaving_note_clears_presence(ctx):
    resp = ctx.http("POST", "/api/presence", token=ctx.token(ALPHA), json_body={"noteId": None})
    resp.check_status(200, "離開筆記")
    check(resp.json.get("people") == [], "離開後應回傳空的在線名單")


@test("即時事件", "未登入不能訂閱")
def test_events_require_token(ctx):
    resp = ctx.http("GET", "/api/events")
    resp.check_status(401, "未登入訂閱即時事件")


@test("即時事件", "收到筆記更新事件")
def test_receives_note_update(ctx):
    stream = ctx.open_stream("/api/events", ALPHA)
    try:
        resp = ctx.http("PUT", "/api/notes/%d" % ctx.note(), token=ctx.token(ALPHA),
                        json_body={"title": "即時事件測試"})
        resp.check_status(200, "觸發筆記更新")
        event = stream.wait_for(lambda item: item.get("type") == "note-updated"
                                and (item.get("note") or {}).get("id") == ctx.note_id, 8)
        check(event is not None, "訂閱者應收到 note-updated 事件")
        check(event["note"].get("access") == "owner", "事件中的權限應依收件者計算")
    finally:
        stream.close()


@test("即時事件", "沒有權限就收不到事件")
def test_events_are_filtered(ctx):
    stream = ctx.open_stream("/api/events", GAMMA)
    try:
        ctx.http("POST", "/api/presence", token=ctx.token(BETA),
                 json_body={"noteId": ctx.note(), "mode": "viewing"})
        ctx.http("PUT", "/api/notes/%d" % ctx.note(), token=ctx.token(ALPHA),
                 json_body={"title": "無權限者不該收到"})
        def is_note_event(item):
            # presence 事件本來就會廣播給所有訂閱者，這裡只在意筆記內容外洩
            if (item.get("note") or {}).get("id") == ctx.note_id:
                return True
            return item.get("type") in ("note-created", "note-updated", "note-deleted",
                                        "note-members", "note-unshared") \
                and item.get("noteId") == ctx.note_id

        event = stream.wait_for(is_note_event, 4)
        check(event is None, "沒有權限的使用者不應收到這篇筆記的事件")
    finally:
        stream.close()


@test("即時事件", "收到在線狀態事件")
def test_receives_presence_event(ctx):
    stream = ctx.open_stream("/api/events", BETA)
    try:
        resp = ctx.http("POST", "/api/presence", token=ctx.token(ALPHA),
                        json_body={"noteId": ctx.note(), "mode": "editing"})
        resp.check_status(200, "好友上報在線狀態")
        event = stream.wait_for(lambda item: item.get("type") == "presence"
                                and item.get("noteId") == ctx.note_id, 8)
        check(event is not None, "好友應收到 presence 事件")
        check(any(person["username"] == ALPHA for person in event.get("people", [])),
              "presence 事件應包含好友")
    finally:
        stream.close()


@test("圖片上傳", "未登入不能上傳")
def test_upload_requires_login(ctx):
    resp = ctx.http("POST", "/api/images/upload", raw=PNG_BYTES, content_type="image/png")
    resp.check_status(401, "未登入上傳圖片")


@test("圖片上傳", "上傳 PNG")
def test_uploads_png(ctx):
    resp = ctx.http("POST", "/api/images/upload", token=ctx.token(ALPHA),
                    raw=PNG_BYTES, content_type="image/png")
    resp.check_status(201, "上傳 PNG 圖片")
    url = resp.json.get("url") or ""
    check(url.startswith("/api/images/"), "回應應帶圖片網址")
    ctx.uploaded_url = url


@test("圖片上傳", "讀回內容一致")
def test_serves_uploaded_bytes(ctx):
    resp = ctx.http("GET", ctx.uploaded_url)
    resp.check_status(200, "讀取上傳的圖片")
    check(resp.body == PNG_BYTES, "讀回的內容應與上傳的位元組一致")
    check("image/png" in resp.headers.get("Content-Type", ""), "Content-Type 應為 image/png")


@test("圖片上傳", "拒絕錯的 Content-Type")
def test_rejects_wrong_content_type(ctx):
    resp = ctx.http("POST", "/api/images/upload", token=ctx.token(ALPHA),
                    raw=PNG_BYTES, content_type="application/pdf")
    resp.check_status(400, "非圖片的 Content-Type")


@test("圖片上傳", "拒絕損壞的圖片")
def test_rejects_broken_image(ctx):
    resp = ctx.http("POST", "/api/images/upload", token=ctx.token(ALPHA),
                    raw=b"this-is-not-an-image", content_type="image/png")
    resp.check_status(400, "損壞的圖片資料")


@test("圖片上傳", "拒絕空圖片")
def test_rejects_empty_image(ctx):
    resp = ctx.http("POST", "/api/images/upload", token=ctx.token(ALPHA),
                    raw=b"", content_type="image/png")
    resp.check_status(413, "空圖片")


@test("圖片上傳", "擋掉路徑穿越")
def test_image_path_traversal(ctx):
    resp = ctx.http("GET", "/api/images/..%2F..%2Fusers.json")
    resp.check_status(404, "路徑穿越嘗試")


@test("監控端點", "狀態快照欄位完整")
def test_monitor_status_snapshot(ctx):
    resp = ctx.http("GET", "/api/monitor/status")
    resp.check_status(200, "讀取監控狀態")
    server = resp.json.get("server") or {}
    for key in ("uptimeSeconds", "onlineCount", "userCount", "noteCount", "sessionCount", "streamCount"):
        check(isinstance(server.get(key), (int, float)), "server.%s 應為數字" % key)
    check(isinstance(resp.json.get("users"), list), "users 應為陣列")


@test("監控端點", "名單顯示在線使用者")
def test_monitor_lists_online_user(ctx):
    ctx.http("POST", "/api/presence", token=ctx.token(BETA),
             json_body={"noteId": ctx.note(), "mode": "viewing"})
    resp = ctx.http("GET", "/api/monitor/status")
    resp.check_status(200, "讀取監控狀態")
    person = next((item for item in resp.json.get("users", []) if item.get("username") == BETA), None)
    check(person is not None, "連線中的使用者應出現在監控名單")
    check(person.get("online") is True and person.get("mode") == "viewing",
          "應顯示在線並標成檢視模式")
    check(person.get("noteTitle") is not None, "應附上正在閱讀的筆記標題")
    check(isinstance(person.get("sessions"), int), "應附上登入 session 數量")


@test("監控端點", "日誌串流先送歷史")
def test_monitor_logs_backlog(ctx):
    stream = ctx.open_stream("/api/monitor/logs")
    try:
        event = stream.wait_for(lambda item: item.get("type") == "backlog", 8)
        check(event is not None, "連上時應先收到 backlog 事件")
        check(isinstance(event.get("lines"), list), "backlog 應帶日誌陣列")
    finally:
        stream.close()


@test("監控端點", "日誌串流即時推送")
def test_monitor_logs_pushes_lines(ctx):
    stream = ctx.open_stream("/api/monitor/logs")
    try:
        stream.wait_for(lambda item: item.get("type") == "backlog", 8)
        ctx.http("POST", "/api/auth/login", json_body={"username": GAMMA, "password": PASSWORD})
        event = stream.wait_for(lambda item: item.get("type") == "line"
                                and GAMMA in str(item.get("text", "")), 8)
        check(event is not None, "新的伺服器日誌應即時推送給監控器")
        check("level" in event and "time" in event, "日誌行應帶 level 與 time")
    finally:
        stream.close()


@test("資料落地", "users.json 內容正確")
def test_users_file(ctx):
    path = ctx.require_tmp() / "users.json"
    check(path.is_file(), "後端應在使用者目錄寫入 users.json")
    data = json.loads(path.read_text(encoding="utf-8"))
    check(isinstance(data, list), "users.json 應是陣列")
    names = {user.get("username") for user in data}
    check({ALPHA, BETA, GAMMA} <= names, "users.json 應包含三個測試帳號")


@test("資料落地", "密碼只存雜湊")
def test_passwords_hashed(ctx):
    path = ctx.require_tmp() / "users.json"
    for user in json.loads(path.read_text(encoding="utf-8")):
        check("password" not in user, "不應儲存明文密碼")
        check(len(user.get("passwordHash", "")) == 64 and user.get("salt"),
              "應存 salt 與 SHA-256 雜湊")


@test("資料落地", "notes.json 內容正確")
def test_notes_file(ctx):
    path = ctx.require_tmp() / "notes.json"
    check(path.is_file(), "後端應寫入 notes.json")
    data = json.loads(path.read_text(encoding="utf-8"))
    check(isinstance(data, list), "notes.json 應是陣列")
    note = next((item for item in data if item.get("id") == ctx.note_id), None)
    check(note is not None, "notes.json 應包含測試筆記")
    check(note.get("owner") == ALPHA, "筆記應記錄建立者")


@test("資料落地", "上傳檔案存在後端")
def test_uploads_stored_in_backend(ctx):
    root = ctx.require_tmp()
    images = root / "data" / "images"
    avatars = root / "data" / "avatars"
    check(images.is_dir() and any(images.iterdir()), "上傳圖片應存在 data/images")
    check(avatars.is_dir() and any(avatars.iterdir()), "頭像應存在 data/avatars")


@test("資料落地", "上傳檔不留在前端目錄")
def test_uploads_not_in_frontend(ctx):
    legacy = ctx.require_tmp() / "frontend" / "assets"
    check(not legacy.exists() or not any(legacy.rglob("*")),
          "上傳檔案不應留在 frontend/assets")


# ────────────────────────────── 測試執行器 ──────────────────────────────

class Runner:
    """依序執行測試，並把狀態與日誌留下來給監控器畫面使用。"""

    def __init__(self, suites, emit=None, notice=""):
        self.suites = suites
        self.emit = emit
        self.notice = notice
        self.results = []
        for suite_name, cases in suites:
            for label, func in cases:
                self.results.append({"suite": suite_name, "label": label, "func": func,
                                     "status": "pending", "ms": 0.0, "error": ""})
        self.lock = threading.RLock()
        self.logs = deque(maxlen=2000)
        self.state = "running"
        self.current = "準備中…"
        self.started_at = time.time()
        self.finished_at = 0.0

    def log(self, level, text):
        entry = {"time": time.strftime("%H:%M:%S"), "level": level, "text": text}
        with self.lock:
            self.logs.append(entry)
        if self.emit:
            self.emit("log", entry)

    def summary(self):
        with self.lock:
            counts = {"pass": 0, "fail": 0, "skip": 0, "pending": 0}
            for record in self.results:
                counts[record["status"]] = counts.get(record["status"], 0) + 1
        counts["done"] = counts["pass"] + counts["fail"] + counts["skip"]
        counts["total"] = len(self.results)
        return counts

    def run(self, ctx):
        self.started_at = time.time()
        with self.lock:
            self.logs.clear()
        self.log("STEP", "── 開始功能測試，共 %d 個案例 ──" % len(self.results))
        if self.notice:
            self.log("STEP", self.notice)
        for suite_name, cases in self.suites:
            self.log("STEP", "── 測試套件：%s（%d 個案例）──" % (suite_name, len(cases)))
            for label, func in cases:
                path = "%s › %s" % (suite_name, label)
                record = next((item for item in self.results
                               if item["suite"] == suite_name and item["label"] == label), None)
                with self.lock:
                    self.current = path
                    if record is not None:
                        record["status"] = "run"
                started = time.time()
                status, error = "pass", ""
                try:
                    func(ctx)
                except TestSkip as skipped:
                    status, error = "skip", str(skipped)
                except TestFailure as failure:
                    status, error = "fail", str(failure)
                except Exception as crash:  # 非預期的例外也要讓整套測試跑完
                    status = "fail"
                    error = "%s: %s" % (type(crash).__name__, crash)
                    self.log("ERROR", traceback.format_exc(limit=2).strip().splitlines()[-1])
                elapsed_ms = (time.time() - started) * 1000
                with self.lock:
                    if record is not None:
                        record["status"] = status
                        record["ms"] = elapsed_ms
                        record["error"] = error
                if status == "pass":
                    self.log("PASS", "✓ %s（%.0f ms）" % (path, elapsed_ms))
                elif status == "skip":
                    self.log("SKIP", "– %s：%s" % (path, error))
                else:
                    self.log("FAIL", "✗ %s：%s" % (path, error))
                if self.emit:
                    self.emit("result", {"suite": suite_name, "label": label,
                                         "status": status, "ms": elapsed_ms, "error": error})
        elapsed = time.time() - self.started_at
        counts = self.summary()
        with self.lock:
            self.state = "done"
            self.finished_at = time.time()
            self.current = "測試完成"
        self.log("STEP", "── 完成：通過 %d、失敗 %d、略過 %d，用時 %.1f 秒 ──"
                 % (counts["pass"], counts["fail"], counts["skip"], elapsed))


class PlainReporter:
    """非互動模式：把結果逐行印出來，方便存成紀錄。"""

    def __init__(self, verbose=False):
        self.verbose = verbose
        self.total = 0
        self.index = 0

    def __call__(self, kind, payload):
        if kind == "log":
            if payload["level"] == "STEP":
                print("\n%s" % payload["text"])
            elif self.verbose and payload["level"] != "PASS":
                print("      %s" % payload["text"])
            return
        if kind != "result":
            return
        self.index += 1
        mark = {"pass": "✓", "fail": "✗", "skip": "–"}.get(payload["status"], "?")
        width = len(str(max(self.total, 1)))
        print("[%*d/%d] %s %s › %s（%.0f ms）"
              % (width, self.index, self.total, mark, payload["suite"], payload["label"], payload["ms"]))
        if payload["error"]:
            print("        %s" % payload["error"])


# ────────────────────────────── 測試用後端 ──────────────────────────────

# 臨時後端只複製執行所需的後端模組。monitor.py 只在互動畫面需要，而臨時後端
# 已用 COLLABNOTE_MONITOR_WINDOW=0 關閉監控視窗，所以不屬於必要依賴。
SERVER_DEPENDENCIES = ("server.py", "database.py", "ledger_service.py")
STARTUP_TIMEOUT = 30.0


class LocalServer:
    """把後端模組複製到暫存目錄後啟動的臨時後端，關閉時整個目錄可刪掉。"""

    def __init__(self, process, root, port, log_path):
        self.process = process
        self.root = root
        self.port = port
        self.log_path = log_path
        self.base_url = "http://127.0.0.1:%d" % port

    def tail(self, lines=15):
        try:
            content = self.log_path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            return "（沒有後端日誌）"
        return "\n".join(content[-lines:]) or "（沒有後端日誌）"

    def stop(self):
        if self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=5)


def pick_free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def port_in_use(port):
    """探測 127.0.0.1:port 是否已被占用。

    先做一次不送任何 HTTP 內容的 TCP 連線探測（涵蓋「已有服務回 200」的情境），
    再嘗試綁定；兩者任一成功都算被占用。Windows 的 SO_REUSEADDR 允許搶用埠，
    所以在 Windows 上改用不帶 SO_REUSEADDR 的綁定測試。
    """
    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    probe.settimeout(0.5)
    try:
        probe.connect(("127.0.0.1", port))
        return True
    except OSError:
        pass
    finally:
        probe.close()
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        if os.name != "nt":
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("127.0.0.1", port))
    except OSError:
        return True
    finally:
        sock.close()
    return False


def build_local_server_env(port, base_env=None):
    """組出臨時後端的乾淨環境：不繼承父行程的 DB、儲存設定或 PYTHONPATH。

    父環境的 COLLABNOTE_* 全部移除（包括 COLLABNOTE_DB_*、COLLABNOTE_STORAGE、
    COLLABNOTE_MONITOR_TOKEN 等），再明確指定 JSON 儲存與 127.0.0.1。PYTHONPATH
    也移除，讓 server.py 只會從自己的暫存目錄 import 這次複製的 database.py 與
    ledger_service.py。
    """
    env = dict(os.environ if base_env is None else base_env)
    for name in list(env):
        if name.startswith("COLLABNOTE_") or name == "PYTHONPATH":
            env.pop(name, None)
    env.update({
        "COLLABNOTE_HOST": "127.0.0.1",
        "COLLABNOTE_PORT": str(port),
        "COLLABNOTE_STORAGE": "json",       # 明確強制 JSON，絕不連 MySQL
        "COLLABNOTE_MONITOR_WINDOW": "0",   # 不要在測試時多開一個監控視窗
        "COLLABNOTE_LOG_STDOUT": "0",
        "PYTHONUNBUFFERED": "1",
    })
    env.pop("ELECTRON_RUN_AS_NODE", None)
    return env


def _server_banner_seen(log_path, port):
    """後端成功綁定後才會印出這行；用它確認應答的是本次啟動的行程。"""
    try:
        text = log_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    return ("Notes API listening on http://127.0.0.1:%d" % port) in text


def start_local_server(root, port=0):
    if not SERVER_SCRIPT.is_file():
        raise RuntimeError("找不到 server.py（預期在 %s）" % SERVER_SCRIPT)
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    for name in SERVER_DEPENDENCIES:
        source = SCRIPT_DIR / name
        if not source.is_file():
            raise RuntimeError("找不到 %s（預期在 %s）" % (name, source))
        shutil.copy2(source, root / name)

    if port:
        if port_in_use(port):
            raise RuntimeError(
                "指定的連接埠 %d 已被占用；拒絕啟動，以免把既有服務誤認為臨時後端。" % port)
    else:
        for _ in range(5):
            port = pick_free_port()
            if not port_in_use(port):
                break
        else:
            raise RuntimeError("找不到可用的本機連接埠。")

    log_path = root / "server.log"
    env = build_local_server_env(port)
    with log_path.open("w", encoding="utf-8") as log_handle:
        try:
            process = subprocess.Popen([sys.executable, str(root / "server.py"), str(port)],
                                       cwd=str(root), env=env, stdout=log_handle,
                                       stderr=subprocess.STDOUT, start_new_session=True)
        except OSError as error:
            raise RuntimeError("無法啟動測試用後端：%s" % error) from error
    server = LocalServer(process, root, port, log_path)
    try:
        deadline = time.time() + STARTUP_TIMEOUT
        while time.time() < deadline:
            if process.poll() is not None:
                raise RuntimeError("測試用後端啟動失敗（離開碼 %s）：\n%s"
                                   % (process.returncode, server.tail()))
            # 先看到「自己的行程」綁定成功，才去問健康檢查；這樣即使埠上有別的
            # 服務回 200，也不會被當成本次測試的臨時後端。
            if _server_banner_seen(log_path, port):
                try:
                    response = http_request(server.base_url, "GET", "/api/health", timeout=2)
                except (urllib.error.URLError, OSError):
                    response = None
                if response is not None and response.status == 200 and process.poll() is None:
                    return server
            time.sleep(0.25)
        raise RuntimeError("測試用後端啟動逾時：\n%s" % server.tail())
    except BaseException:
        server.stop()
        raise


# ────────────────────────────── 監控器畫面 ──────────────────────────────

if monitor_mod is not None:

    class TestMonitor(monitor_mod.Monitor):
        """借用 monitor.py 的外框與按鍵處理，左側改成測試套件、右側顯示測試日誌。"""

        LEVEL_STYLE = {
            "PASS": ("green", "PASS"),
            "FAIL": ("red", "FAIL"),
            "SKIP": ("yellow", "SKIP"),
            "STEP": ("magenta", "STEP"),
            "ERROR": ("red", "ERROR"),
            "INFO": ("grey", "INFO"),
        }

        def __init__(self, runner, title=DEFAULT_TITLE, exit_when_done=False, no_color=False):
            super().__init__("http://127.0.0.1", title=title)
            self.runner = runner
            self.title = title
            self.exit_when_done = exit_when_done
            self.no_color = no_color
            self.done_since = None
            self.logs = runner.logs      # 直接共用執行器的日誌，按鍵捲動才會同步

        def start_tests(self, ctx):
            threading.Thread(target=self.runner.run, args=(ctx,), daemon=True).start()

        def render(self, colors, columns=None, rows=None):
            if columns is None or rows is None:
                size = shutil.get_terminal_size((112, 34))
                columns = columns or size.columns
                rows = rows or size.lines
            columns = max(62, columns - 1)
            rows = max(16, rows)
            inner = columns - 2
            left_width = max(26, min(40, inner // 3))
            right_width = max(20, inner - left_width - 1)
            body_rows = rows - 3

            runner = self.runner
            suites = runner.suites
            with runner.lock:
                results = [dict(item) for item in runner.results]
                logs = list(runner.logs)
                state = runner.state
                current = runner.current
                started_at = runner.started_at
                finished_at = runner.finished_at
                paused = self.paused
                offset = self.offset if self.paused else 0

            stats = {name: {"total": len(cases), "done": 0, "pass": 0, "fail": 0, "skip": 0}
                     for name, cases in suites}
            for item in results:
                bucket = stats.get(item["suite"])
                # 還在跑（run）與尚未開始（pending）的都不列入完成數
                if bucket is None or item["status"] not in ("pass", "fail", "skip"):
                    continue
                bucket["done"] += 1
                bucket[item["status"]] += 1
            done = sum(bucket["done"] for bucket in stats.values())
            total = sum(bucket["total"] for bucket in stats.values())
            passed = sum(bucket["pass"] for bucket in stats.values())
            failed = sum(bucket["fail"] for bucket in stats.values())
            skipped = sum(bucket["skip"] for bucket in stats.values())
            settled = sum(1 for bucket in stats.values() if bucket["total"] and bucket["done"] == bucket["total"])

            # 左側：測試套件進度
            left = [colors.bold + "測試進度 %d/%d　套件 %d/%d" % (done, total, settled, len(suites))
                    + colors.reset]
            for name, _ in suites:
                bucket = stats[name]
                if bucket["fail"]:
                    mark, color = "✗", colors.red
                elif bucket["total"] and bucket["done"] == bucket["total"]:
                    mark, color = "✓", colors.green
                elif bucket["done"]:
                    mark, color = "◐", colors.yellow
                else:
                    mark, color = "○", colors.grey
                text = "%s %s" % (mark, name)
                tail = "%d/%d" % (bucket["done"], bucket["total"])
                gap = max(1, left_width - 4
                          - monitor_mod.display_width(monitor_mod.plain(text))
                          - monitor_mod.display_width(tail))
                left.append(color + text + colors.reset + " " * gap + tail)
            left.append("")
            left.append(colors.grey + "▶ " + monitor_mod.truncate(current, max(4, left_width - 4))
                        + colors.reset)

            # 右側：測試日誌（精簡模式只留問題與套件標題）
            hidden = {"PASS", "STEP"} if self.show_static else set()
            visible = [entry for entry in logs if entry.get("level") not in hidden]
            header = colors.bold + "測試日誌" + colors.reset
            tail_note = (colors.yellow + "已暫停" if paused else colors.green + "跟隨中") + colors.reset
            if offset:
                tail_note += colors.grey + " (-%d)" % offset + colors.reset
            gap = max(1, right_width - 2
                      - monitor_mod.display_width(monitor_mod.plain(header))
                      - monitor_mod.display_width(monitor_mod.plain(tail_note)))
            right = [header + " " * gap + tail_note]
            end = max(0, len(visible) - offset)
            start = max(0, end - (body_rows - 1))
            for entry in visible[start:end]:
                level = str(entry.get("level", "INFO")).upper()
                color_name, label = self.LEVEL_STYLE.get(level, ("reset", level[:4]))
                color = getattr(colors, color_name, "")
                stamp = colors.grey + monitor_mod.fit(entry.get("time", ""), 8) + colors.reset
                badge = color + monitor_mod.fit(label, 5) + colors.reset
                message_width = max(12, right_width - 18)
                right.append("%s %s %s"
                             % (stamp, badge, monitor_mod.fit(entry.get("text", ""), message_width)))

            # 外框
            title = " CollabNote 功能測試 "
            if state == "done":
                if failed:
                    state_text, state_color = "完成，%d 項失敗" % failed, colors.red
                else:
                    state_text, state_color = "全部通過", colors.green
            else:
                state_text, state_color = "執行中 %d/%d" % (done, total), colors.yellow
            right_corner = state_color + "● " + state_text + colors.reset + " "
            filler = inner - monitor_mod.display_width(title) - monitor_mod.display_width(monitor_mod.plain(right_corner))
            lines = ["┌" + title + "─" * max(0, filler) + right_corner + "┐"]
            for index in range(body_rows):
                left_cell = (" " + monitor_mod.fit(left[index], left_width - 2) + " "
                             if index < len(left) else " " * left_width)
                right_cell = (" " + monitor_mod.fit(right[index], right_width - 2) + " "
                              if index < len(right) else " " * right_width)
                lines.append("│" + left_cell + "│" + right_cell + "│")
            lines.append("└" + "─" * inner + "┘")

            hint = "q 離開  p %s  c 清空  a 精簡模式(%s)  ↑↓ 捲動" % (
                "跟隨" if paused else "暫停", "開" if self.show_static else "關")
            elapsed = max(0.0, (finished_at or time.time()) - started_at)
            footer = "%s  │  完成 %d/%d  通過 %d  失敗 %d  略過 %d  用時 %.1fs" % (
                hint, done, total, passed, failed, skipped, elapsed)
            lines.append(monitor_mod.fit(footer, columns))

            if self.exit_when_done and state == "done":
                if self.done_since is None:
                    self.done_since = time.time()
                elif time.time() - self.done_since > 2.0:
                    self.stopping = True
            return lines


# ────────────────────────────── 命令列 ──────────────────────────────

def select_tests(only, skip):
    selected = []
    for suite_name, label, func in TESTS:
        path = "%s › %s" % (suite_name, label)
        if only and not any(re.search(pattern, path) for pattern in only):
            continue
        if skip and any(re.search(pattern, path) for pattern in skip):
            continue
        selected.append((suite_name, label, func))
    return selected


def build_parser():
    parser = argparse.ArgumentParser(
        description="CollabNote 功能測試監控器：單一檔案跑完整套後端功能測試",
        epilog="測試案例依定義順序執行，且共用同一組測試帳號與筆記。")
    parser.add_argument("--url", default="", help="改測執行中的後端（會寫入該後端的資料）")
    parser.add_argument("--port", type=int, default=0, help="臨時後端的連接埠（0 表示自動挑空閒埠）")
    parser.add_argument("--plain", action="store_true", help="不使用全螢幕，逐行輸出測試結果")
    parser.add_argument("--only", action="append", default=[], metavar="關鍵字",
                        help="只跑名稱符合關鍵字的測試，可重複指定")
    parser.add_argument("--skip", action="append", default=[], metavar="關鍵字",
                        help="跳過名稱符合關鍵字的測試，可重複指定")
    parser.add_argument("--list", action="store_true", help="列出所有測試後結束")
    parser.add_argument("--keep", action="store_true", help="保留暫存目錄（測試用後端的資料）")
    parser.add_argument("--verbose", action="store_true", help="在 --plain 模式下也印出伺服器日誌")
    parser.add_argument("--exit-when-done", action="store_true", help="測試跑完後兩秒自動關閉畫面")
    parser.add_argument("--no-color", action="store_true", help="關閉顏色")
    return parser


def print_test_list():
    print("共 %d 個測試案例：" % len(TESTS))
    for suite_name, cases in group_tests(TESTS):
        print("\n  %s（%d）" % (suite_name, len(cases)))
        for label, _ in cases:
            print("    - %s" % label)


def main(argv=None):
    args = build_parser().parse_args(argv)
    if args.list:
        print_test_list()
        return 0
    selected = select_tests(args.only, args.skip)
    if not selected:
        print("沒有符合條件的測試案例。")
        return 1
    suites = group_tests(selected)
    notice = ""
    if (args.only or args.skip) and len(selected) != len(TESTS):
        notice = ("提醒：--only／--skip 會跳過前置案例，共用狀態可能不完整，"
                  "部分測試會因缺少前置資料而失敗。")

    tmp_dir = None
    server = None
    viewer = None
    try:
        if args.url:
            base_url = args.url.rstrip("/")
            print("測試目標：%s（資料會寫進這個後端的資料檔）" % base_url)
        else:
            tmp_dir = Path(tempfile.mkdtemp(prefix="collabnote-selftest-"))
            try:
                server = start_local_server(tmp_dir, args.port)
            except Exception as error:
                print("無法啟動測試用後端：%s" % error)
                return 2
            base_url = server.base_url
        ctx = World(base_url, tmp_dir)

        interactive = (not args.plain and monitor_mod is not None
                       and sys.stdin.isatty() and sys.stdout.isatty())
        if not interactive:
            if args.plain is False and monitor_mod is None:
                print("找不到 monitor.py，改用逐行輸出模式。")
            runner = Runner(suites, emit=PlainReporter(verbose=args.verbose), notice=notice)
            reporter = runner.emit
            reporter.total = len(selected)
            runner.run(ctx)
            counts = runner.summary()
            print("\n完成 %d/%d：通過 %d、失敗 %d、略過 %d"
                  % (counts["done"], counts["total"], counts["pass"], counts["fail"], counts["skip"]))
            if counts["fail"]:
                print("失敗案例：")
                for record in runner.results:
                    if record["status"] == "fail":
                        print("  - %s › %s：%s" % (record["suite"], record["label"], record["error"]))
            return 1 if counts["fail"] else 0

        runner = Runner(suites, notice=notice)
        viewer = TestMonitor(runner, exit_when_done=args.exit_when_done, no_color=args.no_color)
        colors = monitor_mod.Colors(not args.no_color and sys.stdout.isatty())

        def handle_signal(signum, frame):
            viewer.stopping = True

        for name in ("SIGINT", "SIGTERM"):
            if hasattr(signal, name):
                try:
                    signal.signal(getattr(signal, name), handle_signal)
                except (ValueError, OSError):
                    pass

        viewer.start_tests(ctx)
        viewer.run(colors)
        counts = runner.summary()
        return 1 if counts["fail"] else 0
    finally:
        try:
            if viewer is not None:
                viewer.stop()
        finally:
            try:
                if server is not None:
                    server.stop()
            finally:
                if tmp_dir is not None:
                    if args.keep:
                        print("暫存目錄保留在：%s" % tmp_dir)
                    else:
                        shutil.rmtree(tmp_dir, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
