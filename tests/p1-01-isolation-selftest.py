#!/usr/bin/env python3
"""P1-01 回歸自檢：monitor-tests.py 臨時後端的依賴、資料與環境隔離。

用法：
    /usr/local/bin/python3 tests/p1-01-isolation-selftest.py
    python3 tests/p1-01-isolation-selftest.py

驗證重點：
  * 從「乾淨檢出」副本（只有 git 追蹤檔案 + monitor-tests.py，沒有 .env、
    users.json、notes.json、data/、.local/）以 --plain 跑完整案例。
  * 臨時後端只複製 server.py + database.py + ledger_service.py；強制 COLLABNOTE_STORAGE=json；
    父環境的 COLLABNOTE_* 與 PYTHONPATH 都不會被傳入（以 DB／代理 TCP canary
    與 PIL 陷阱模組驗證），所有測試資料都寫進暫存目錄。
  * 指定的 --port 若已被（就算會回健康 200 的）服務占用，必須在啟動前拒絕；
    就算埠上有健康服務，沒有本次行程的監聽日誌也不會被當成就緒。
  * 啟動失敗會停掉子行程並刪除暫存目錄；--url 維持原本「測現成後端」語意。
  * .gitignore 已精確解除 monitor-tests.py 的忽略，其他敏感資料仍被忽略。

全程只使用系統暫存目錄與乾淨副本；不連接任何資料庫，也不讀寫倉庫的實際資料。
若父環境的 DB 設定真的洩漏，DB canary 會收到連線而讓這個自檢失敗。
"""

import hashlib
import importlib.util
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MONITOR = ROOT / "monitor-tests.py"
SELFTEST_PREFIX = "collabnote-selftest-"
CASES = []
CTX = {}


def case(name):
    def decorate(func):
        CASES.append((name, func))
        return func
    return decorate


# ────────────────────────────── 小工具 ──────────────────────────────

def sha256_file(path):
    digest = hashlib.sha256()
    with open(path, "rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def clean_base_env():
    """模擬乾淨的父環境：沒有 PYTHONPATH，也沒有任何 COLLABNOTE_* 設定。"""
    env = dict(os.environ)
    for key in list(env):
        if key.startswith("COLLABNOTE_") or key == "PYTHONPATH":
            env.pop(key, None)
    return env


def find_backend_python():
    """挑一個已安裝 requirements.txt 依賴的 Python 來跑 monitor-tests.py。"""
    seen = set()
    candidates = [
        os.environ.get("P1_01_PYTHON", ""),
        sys.executable,
        shutil.which("python3") or "",
        "/usr/local/bin/python3",
        "/opt/homebrew/bin/python3",
    ]
    for candidate in candidates:
        if not candidate or candidate in seen or not os.path.isfile(candidate):
            continue
        seen.add(candidate)
        probe = subprocess.run([candidate, "-c", "import PIL, bleach"],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if probe.returncode == 0:
            return candidate
    raise RuntimeError(
        "找不到已安裝 Pillow 與 bleach 的 Python；請先執行 "
        "python3 -m pip install -r requirements.txt，或以 P1_01_PYTHON 指定。")


def load_monitor_module():
    spec = importlib.util.spec_from_file_location("monitor_tests_p1_01", MONITOR)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def run_monitor(python, cwd, args, env, timeout=180):
    started = time.time()
    completed = subprocess.run(
        [python, str(cwd / "monitor-tests.py")] + list(args),
        cwd=str(cwd), env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        timeout=timeout)
    return completed.returncode, completed.stdout.decode("utf-8", "replace"), time.time() - started


def code_manifest(root):
    """檔案清單與內容哈希；略過 __pycache__（Python 匯入 monitor.py 的位元組碼）。"""
    manifest = {}
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(root).as_posix()
        if "__pycache__" in path.parts:
            continue
        manifest[rel] = (path.stat().st_size, sha256_file(path))
    return manifest


def business_snapshot(root):
    """倉庫實際業務資料的快照：存在與否都不能被自檢改變。"""
    snapshot = {}
    for name in ("notes.json", "users.json", "ledgers.json"):
        path = root / name
        snapshot[name] = ((path.stat().st_size, sha256_file(path))
                          if path.is_file() else None)
    data_dir = root / "data"
    if data_dir.is_dir():
        digest = hashlib.sha256()
        count = 0
        for path in sorted(data_dir.rglob("*")):
            if path.is_file() and path.name != ".DS_Store":
                digest.update(path.relative_to(data_dir).as_posix().encode("utf-8"))
                digest.update(path.read_bytes())
                count += 1
        snapshot["data"] = (count, digest.hexdigest())
    else:
        snapshot["data"] = None
    return snapshot


def git_tracked_files():
    completed = subprocess.run(["git", "-C", str(ROOT), "ls-files", "-z"],
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if completed.returncode != 0:
        raise RuntimeError("git ls-files 失敗：%s" % completed.stderr.decode("utf-8", "replace"))
    return [item for item in completed.stdout.decode("utf-8").split("\0") if item]


def make_clean_checkout(dest):
    """只放進「乾淨檢出」會有的檔案：git 追蹤檔 + 本次要入庫的 monitor-tests.py。"""
    files = set(git_tracked_files())
    files.add("monitor-tests.py")
    for rel in sorted(files):
        source = ROOT / rel
        if not source.is_file():
            continue
        target = dest / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, target)
    return dest


def pid_alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def wait_until(predicate, timeout=3.0, interval=0.05):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return predicate()


def selftest_dirs(parent):
    try:
        return [path for path in parent.iterdir() if path.name.startswith(SELFTEST_PREFIX)]
    except OSError:
        return []


# ────────────────────────────── 測試替身 ──────────────────────────────

class DummyHealth:
    """一個會對任何 GET 回 200 {"ok": true} 的「別人家後端」。"""

    def __init__(self):
        owner = self
        self.hits = 0
        self.lock = threading.Lock()

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                with owner.lock:
                    owner.hits += 1
                body = json.dumps({"ok": True}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc_info):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        return False


class TcpCanary:
    """記錄有沒有任何 TCP 連線進來的 canary；用於 DB 設定與代理洩漏偵測。"""

    def __init__(self):
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(16)
        self.sock.settimeout(0.2)
        self.port = self.sock.getsockname()[1]
        self.count = 0
        self.lock = threading.Lock()
        self._stop = threading.Event()
        self.thread = threading.Thread(target=self._run, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc_info):
        self.close()
        return False

    def _run(self):
        while not self._stop.is_set():
            try:
                connection, _ = self.sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            with self.lock:
                self.count += 1
            try:
                connection.close()
            except OSError:
                pass

    def close(self):
        self._stop.set()
        try:
            self.sock.close()
        except OSError:
            pass
        self.thread.join(timeout=2)


# ────────────────────────────── 案例 ──────────────────────────────

@case("交付：.gitignore 只解除 monitor-tests.py，乾淨副本不含私有資料")
def case_delivery(ctx):
    ignore = (ROOT / ".gitignore").read_text(encoding="utf-8")
    ignore_lines = [line.strip() for line in ignore.splitlines()]
    assert "/monitor-tests.py" not in ignore_lines, ".gitignore 仍忽略 monitor-tests.py"
    if (ROOT / ".git").exists():
        def ignored(rel):
            return subprocess.run(["git", "-C", str(ROOT), "check-ignore", "-q", rel],
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0
        assert not ignored("monitor-tests.py"), "git 仍把 monitor-tests.py 視為忽略"
        for rel in (".env", "users.json", "notes.json", "ledgers.json", "data/x", ".local/x"):
            assert ignored(rel), "原本應被忽略的資料路徑不再忽略：%s" % rel
        assert not ignored(".env.example"), ".env.example 應為可追蹤的範本"

    clean = ctx["clean"]
    for banned in (".env", "users.json", "notes.json", "ledgers.json", "data", ".local",
                   "node_modules", "dist"):
        assert not (clean / banned).exists(), "乾淨副本不應含私有／本機資料：%s" % banned
    for needed in ("monitor-tests.py", "server.py", "database.py", "ledger_service.py", "monitor.py",
                   "requirements.txt", ".env.example"):
        assert (clean / needed).is_file(), "乾淨副本缺少 %s" % needed

    script = MONITOR.read_text(encoding="utf-8")
    for forbidden in ("/Volumes/", "/Users/", "COLLABNOTE_DB_PASSWORD=change-me"):
        assert forbidden not in script, "monitor-tests.py 不應帶入本機路徑或私人設定：%s" % forbidden
    return "監聽 → monitor-tests.py 可追蹤；.env/.local/data/真實資料仍被忽略"


@case("單元：build_local_server_env 剝離父環境 DB 設定與 PYTHONPATH，強制 JSON")
def case_env_builder(ctx):
    module = ctx["module"]
    base = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": "/tmp/fake-home",
        "LANG": "C.UTF-8",
        "COLLABNOTE_STORAGE": "mysql",
        "COLLABNOTE_DB_HOST": "db.example.invalid",
        "COLLABNOTE_DB_PORT": "3306",
        "COLLABNOTE_DB_NAME": "prod_notes",
        "COLLABNOTE_DB_USER": "prod_user",
        "COLLABNOTE_DB_PASSWORD": "not-a-real-password",
        "COLLABNOTE_MONITOR_TOKEN": "parent-secret",
        "COLLABNOTE_HOST": "0.0.0.0",
        "COLLABNOTE_LOG_STDOUT": "1",
        "COLLABNOTE_MONITOR_WINDOW": "1",
        "PYTHONPATH": "/tmp/should-not-leak",
        "PYTHONUNBUFFERED": "0",
        "ELECTRON_RUN_AS_NODE": "1",
    }
    env = module.build_local_server_env(4567, base)
    assert env["COLLABNOTE_STORAGE"] == "json"
    assert env["COLLABNOTE_HOST"] == "127.0.0.1"
    assert env["COLLABNOTE_PORT"] == "4567"
    assert env["COLLABNOTE_MONITOR_WINDOW"] == "0"
    assert env["COLLABNOTE_LOG_STDOUT"] == "0"
    assert env["PYTHONUNBUFFERED"] == "1"
    leftover = [key for key in env
                if key.startswith("COLLABNOTE_") and key not in {
                    "COLLABNOTE_HOST", "COLLABNOTE_PORT", "COLLABNOTE_STORAGE",
                    "COLLABNOTE_MONITOR_WINDOW", "COLLABNOTE_LOG_STDOUT"}]
    assert not leftover, "父環境 COLLABNOTE_* 殘留：%s" % leftover
    assert "PYTHONPATH" not in env and "ELECTRON_RUN_AS_NODE" not in env
    assert env["PATH"] == base["PATH"] and env["HOME"] == base["HOME"], "不應清掉無關環境"
    assert "database.py" in module.SERVER_DEPENDENCIES
    assert "ledger_service.py" in module.SERVER_DEPENDENCIES
    return "只保留白名單設定；COLLABNOTE_DB_*、token、PYTHONPATH 均未傳入"


@case("單元：port_in_use 能辨識健康 200 的既有服務")
def case_port_in_use(ctx):
    module = ctx["module"]
    with DummyHealth() as health:
        assert module.port_in_use(health.port) is True
        assert health.hits == 0, "port_in_use 不應送出 HTTP 請求"
        # 綁定但還沒 listen 的埠也算占用（TCP 探測會被拒絕，要靠綁定測試攔下）
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        if os.name != "nt":
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("127.0.0.1", 0))
        bind_port = sock.getsockname()[1]
        try:
            assert module.port_in_use(bind_port) is True
        finally:
            sock.close()
    assert module.port_in_use(health.port) is False, "服務關閉後應視為可用"
    return "listen 中與僅 bind 的埠都會被判占用；未送 HTTP"


@case("CLI：--port 指向既有健康後端時啟動前拒絕，且清理暫存目錄")
def case_occupied_port(ctx):
    module = ctx["module"]
    with DummyHealth() as health:
        env = clean_base_env()
        env["TMPDIR"] = str(ctx["tmp_port"])
        code, out, elapsed = run_monitor(
            ctx["python"], ctx["clean"], ["--plain", "--port", str(health.port)], env, timeout=60)
        assert code == 2, "占用埠應以退出碼 2 結束（實際 %s）\n%s" % (code, out[-1500:])
        assert "已被占用" in out and "指定的連接埠" in out, out[-1500:]
        assert health.hits == 0, "拒絕前不應向既有健康服務送出 HTTP（實際 %d 次）" % health.hits
        leftovers = selftest_dirs(ctx["tmp_port"])
        assert not leftovers, "啟動失敗仍留下暫存目錄：%s" % leftovers
    return "exit=2、既有服務 0 次 HTTP、TMPDIR 無殘留（%.2fs）" % elapsed


@case("單元：就緒必須是本次啟動的行程，不能被埠上健康 200 的服務騙過")
def case_readiness_owned(ctx):
    module = ctx["module"]
    work = ctx["work"]
    fake_src = work / "fake-sleep-src"
    fake_src.mkdir(parents=True, exist_ok=True)
    (fake_src / "database.py").write_text("# fake dependency\n", encoding="utf-8")
    (fake_src / "ledger_service.py").write_text("# fake dependency\n", encoding="utf-8")
    (fake_src / "server.py").write_text(
        "import os, time\n"
        "from pathlib import Path\n"
        "Path(__file__).with_name('child.pid').write_text(str(os.getpid()))\n"
        "print('fake backend awake, not listening', flush=True)\n"
        "time.sleep(60)\n",
        encoding="utf-8")
    root = work / "fake-sleep-run"
    root.mkdir(parents=True, exist_ok=True)
    saved = (module.SCRIPT_DIR, module.SERVER_SCRIPT, module.STARTUP_TIMEOUT, module.port_in_use)
    try:
        module.SCRIPT_DIR = fake_src
        module.SERVER_SCRIPT = fake_src / "server.py"
        module.STARTUP_TIMEOUT = 1.2
        module.port_in_use = lambda port: False   # 模擬預檢後才被別的服務搶占的競態
        with DummyHealth() as health:
            try:
                module.start_local_server(root, health.port)
                raise AssertionError("不應把既有健康服務當成本次臨時後端")
            except RuntimeError as error:
                assert "逾時" in str(error), str(error)
            assert health.hits == 0, "未見自己的監聽日誌前不應去問健康檢查"
        pid = int((root / "child.pid").read_text(encoding="utf-8"))
        assert wait_until(lambda: not pid_alive(pid), 3.0), "逾時後子行程未被停止"
    finally:
        (module.SCRIPT_DIR, module.SERVER_SCRIPT,
         module.STARTUP_TIMEOUT, module.port_in_use) = saved
        shutil.rmtree(fake_src, ignore_errors=True)
        shutil.rmtree(root, ignore_errors=True)
    return "別家 200 不被接受、不送 HTTP、逾時子行程已停止"


@case("CLI：指定空閒 --port 會真的綁在該埠並正常通過")
def case_explicit_free_port(ctx):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    env = clean_base_env()
    env["TMPDIR"] = str(ctx["tmp_free_port"])
    code, out, elapsed = run_monitor(
        ctx["python"], ctx["clean"],
        ["--plain", "--only", "健康檢查", "--port", str(port), "--keep"], env, timeout=90)
    assert code == 0, "指定空閒 --port 應可通過（exit %s）\n%s" % (code, out[-2000:])
    assert "健康檢查回應 ok" in out and "失敗 0" in out, out[-1500:]
    kept_match = re.search(r"暫存目錄保留在：(.+)$", out, re.M)
    assert kept_match, "找不到 --keep 印出的暫存目錄"
    kept = Path(kept_match.group(1).strip())
    try:
        log = (kept / "server.log").read_text(encoding="utf-8", errors="replace")
        assert ("Notes API listening on http://127.0.0.1:%d" % port) in log, log[-1200:]
    finally:
        shutil.rmtree(kept, ignore_errors=True)
    assert not selftest_dirs(ctx["tmp_free_port"]), "指定埠跑完仍有暫存目錄殘留"
    return "port=%d 綁定成功、健康檢查 200、暫存目錄已清理（%.2fs）" % (port, elapsed)


@case("單元：啟動失敗回報日誌／離開碼、停掉子行程；缺 database.py 立即報錯")
def case_startup_failure(ctx):
    module = ctx["module"]
    work = ctx["work"]
    fake_src = work / "fake-fail-src"
    fake_src.mkdir(parents=True, exist_ok=True)
    (fake_src / "database.py").write_text("# fake dependency\n", encoding="utf-8")
    (fake_src / "ledger_service.py").write_text("# fake dependency\n", encoding="utf-8")
    (fake_src / "server.py").write_text(
        "import os, sys\n"
        "from pathlib import Path\n"
        "Path(__file__).with_name('child.pid').write_text(str(os.getpid()))\n"
        "print('simulated startup failure', file=sys.stderr, flush=True)\n"
        "sys.exit(3)\n",
        encoding="utf-8")
    root = work / "fake-fail-run"
    root.mkdir(parents=True, exist_ok=True)
    saved = (module.SCRIPT_DIR, module.SERVER_SCRIPT, module.STARTUP_TIMEOUT, module.port_in_use)
    try:
        module.SCRIPT_DIR = fake_src
        module.SERVER_SCRIPT = fake_src / "server.py"
        module.STARTUP_TIMEOUT = 10.0
        try:
            module.start_local_server(root, module.pick_free_port())
            raise AssertionError("假後端立即失敗，應拋出 RuntimeError")
        except RuntimeError as error:
            message = str(error)
            assert "離開碼 3" in message and "simulated startup failure" in message, message
        pid = int((root / "child.pid").read_text(encoding="utf-8"))
        assert wait_until(lambda: not pid_alive(pid), 3.0), "啟動失敗後子行程仍在跑"

        # 缺少 database.py 時應在啟動任何行程前就報錯（原 P1-01 的直接成因）
        missing_src = work / "fake-missing-src"
        missing_src.mkdir(parents=True, exist_ok=True)
        (missing_src / "server.py").write_text("raise SystemExit(0)\n", encoding="utf-8")
        module.SCRIPT_DIR = missing_src
        module.SERVER_SCRIPT = missing_src / "server.py"
        root2 = work / "fake-missing-run"
        root2.mkdir(parents=True, exist_ok=True)
        try:
            module.start_local_server(root2, module.pick_free_port())
            raise AssertionError("缺少 database.py 應立即報錯")
        except RuntimeError as error:
            assert "database.py" in str(error) and "找不到" in str(error), str(error)
        assert not (root2 / "child.pid").exists(), "缺依賴時不應真的啟動後端"
    finally:
        (module.SCRIPT_DIR, module.SERVER_SCRIPT,
         module.STARTUP_TIMEOUT, module.port_in_use) = saved
        shutil.rmtree(fake_src, ignore_errors=True)
        shutil.rmtree(root, ignore_errors=True)
        shutil.rmtree(work / "fake-missing-src", ignore_errors=True)
        shutil.rmtree(work / "fake-missing-run", ignore_errors=True)
    return "失敗時保留日誌並停子行程；缺 database.py 在 spawn 前就報錯"


@case("乾淨檢出 --plain 全套：無 PYTHONPATH、只寫暫存目錄、74/74 通過")
def case_clean_full_run(ctx):
    clean = ctx["clean"]
    env = clean_base_env()
    env["TMPDIR"] = str(ctx["tmp_default"])
    assert "PYTHONPATH" not in env and not any(k.startswith("COLLABNOTE_") for k in env)
    code, out, elapsed = run_monitor(ctx["python"], clean, ["--plain", "--keep"], env, timeout=240)
    assert code == 0, "乾淨檢出 --plain 失敗（exit %s）\n%s" % (code, out[-3000:])
    assert "健康檢查回應 ok" in out and "失敗 0" in out, out[-2000:]
    summary = re.search(r"完成 (\d+)/(\d+)：通過 (\d+)、失敗 (\d+)、略過 (\d+)", out)
    assert summary, "找不到執行摘要\n%s" % out[-1500:]
    total, done, passed, failed, skipped = (int(value) for value in summary.groups())
    assert total == done == passed and total > 0, summary.group(0)
    assert failed == 0 and skipped == 0, summary.group(0)

    kept_match = re.search(r"暫存目錄保留在：(.+)$", out, re.M)
    assert kept_match, "找不到 --keep 印出的暫存目錄"
    kept = Path(kept_match.group(1).strip())
    try:
        assert kept.is_dir()
        assert str(kept.resolve()).startswith(str(ctx["tmp_default"].resolve()) + os.sep), kept
        for name in ("server.py", "database.py", "ledger_service.py"):
            assert (kept / name).is_file(), "暫存目錄缺 %s" % name
            assert sha256_file(kept / name) == sha256_file(clean / name), \
                "暫存目錄的 %s 不是原始模組的複本" % name
        for name in ("users.json", "notes.json"):
            assert (kept / name).is_file(), "測試資料應落在暫存目錄：%s" % (kept / name)
        assert (kept / "data" / "images").is_dir() and (kept / "data" / "avatars").is_dir()
        log = (kept / "server.log").read_text(encoding="utf-8", errors="replace")
        assert re.search(r"Notes API listening on http://127\.0\.0\.1:\d+", log), log[-1500:]
        assert "MySQL backend unavailable" not in log, "不應嘗試 MySQL 後退回 JSON"
        assert "ModuleNotFoundError" not in log, log[-1500:]
        # 資料只進上面這個暫存目錄，乾淨檢出不得被寫入業務資料
        for name in ("users.json", "notes.json", "ledgers.json"):
            assert not (clean / name).exists(), "暫存測試污染了乾淨檢出：%s" % name
        assert not (clean / "data").exists(), "暫存測試寫入了乾淨檢出的 data/"
        assert code_manifest(clean) == ctx["clean_manifest"], "乾淨檢出（除 __pycache__）被修改"
    finally:
        shutil.rmtree(kept, ignore_errors=True)
    assert not selftest_dirs(ctx["tmp_default"]), "測試結束仍有暫存目錄殘留"
    return "%d/%d 通過（%.1fs）；有 server.py+database.py+ledger_service.py 複本、JSON 落地、無 MySQL 字樣" % (
        passed, total, elapsed)


@case("惡意父環境全套：DB／代理 canary 均 0 連線、PYTHONPATH 陷阱未觸發")
def case_hostile_env(ctx):
    clean = ctx["clean"]
    work = ctx["work"]
    trap = work / "pythonpath-trap"
    trap.mkdir(parents=True, exist_ok=True)
    # 只有後端 server 會 import PIL／bleach；父 monitor-tests 行程不會 import 它們。
    # 若 PYTHONPATH 被繼承，server 會載入陷阱模組、留下記號並啟動失敗。
    (trap / "PIL.py").write_text(
        "from pathlib import Path\n"
        "Path(__file__).with_name('PIL_TRAP').write_text('executed', encoding='utf-8')\n"
        "raise ImportError('PYTHONPATH trap: 父環境的 PIL 被載入了')\n",
        encoding="utf-8")
    (trap / "bleach.py").write_text(
        "from pathlib import Path\n"
        "Path(__file__).with_name('BLEACH_TRAP').write_text('executed', encoding='utf-8')\n"
        "raise ImportError('PYTHONPATH trap: 父環境的 bleach 被載入了')\n",
        encoding="utf-8")

    with TcpCanary() as db_canary, TcpCanary() as proxy_canary:
        env = clean_base_env()
        env.update({
            "TMPDIR": str(ctx["tmp_hostile"]),
            # 若父環境的資料庫設定被繼承，第一個需要儲存的請求就會連到 db_canary
            "COLLABNOTE_STORAGE": "mysql",
            "COLLABNOTE_DB_HOST": "127.0.0.1",
            "COLLABNOTE_DB_PORT": str(db_canary.port),
            "COLLABNOTE_DB_NAME": "p1_01_forbidden_real_db",
            "COLLABNOTE_DB_USER": "p1_01_canary_user",
            "COLLABNOTE_DB_PASSWORD": "p1-01-canary-not-a-real-password",
            "COLLABNOTE_MONITOR_TOKEN": "parent-monitor-token-should-not-leak",
            "COLLABNOTE_HOST": "0.0.0.0",
            "COLLABNOTE_LOG_STDOUT": "1",
            "COLLABNOTE_MONITOR_WINDOW": "1",
            "PYTHONPATH": str(trap),
            # 若本地請求走了環境代理，就會連到 proxy_canary 而無法完成
            "http_proxy": "http://127.0.0.1:%d" % proxy_canary.port,
            "HTTP_PROXY": "http://127.0.0.1:%d" % proxy_canary.port,
            "https_proxy": "http://127.0.0.1:%d" % proxy_canary.port,
            "HTTPS_PROXY": "http://127.0.0.1:%d" % proxy_canary.port,
            "all_proxy": "http://127.0.0.1:%d" % proxy_canary.port,
            "ALL_PROXY": "http://127.0.0.1:%d" % proxy_canary.port,
            "no_proxy": "",
            "NO_PROXY": "",
        })
        code, out, elapsed = run_monitor(ctx["python"], clean, ["--plain", "--keep"], env, timeout=240)

        assert not (trap / "PIL_TRAP").exists(), "PYTHONPATH 洩漏到臨時後端（PIL 陷阱被執行）"
        assert not (trap / "BLEACH_TRAP").exists(), "PYTHONPATH 洩漏到臨時後端（bleach 陷阱被執行）"
        with db_canary.lock:
            db_hits = db_canary.count
        with proxy_canary.lock:
            proxy_hits = proxy_canary.count
        assert db_hits == 0, "有 %d 次連線打到 DB canary：父環境 DB 設定洩漏或真的連了資料庫" % db_hits
        assert proxy_hits == 0, "有 %d 次連線打到代理 canary：本地請求沒有繞過環境代理" % proxy_hits
        assert code == 0, "惡意父環境下 --plain 失敗（exit %s）\n%s" % (code, out[-3000:])
        assert "失敗 0" in out and "健康檢查回應 ok" in out, out[-2000:]

        kept_match = re.search(r"暫存目錄保留在：(.+)$", out, re.M)
        assert kept_match, "找不到 --keep 印出的暫存目錄"
        kept = Path(kept_match.group(1).strip())
        try:
            log = (kept / "server.log").read_text(encoding="utf-8", errors="replace")
            assert "MySQL backend unavailable" not in log
            assert "MySQL" not in log and "mysql" not in log, "後端日誌不應出現 MySQL 相關訊息\n%s" % log[-1000:]
            assert re.search(r"Notes API listening on http://127\.0\.0\.1:\d+", log)
            assert (kept / "users.json").is_file() and (kept / "notes.json").is_file()
        finally:
            shutil.rmtree(kept, ignore_errors=True)

        for name in ("users.json", "notes.json", "ledgers.json", "data"):
            assert not (clean / name).exists(), "惡意環境測試污染了乾淨檢出：%s" % name
        assert code_manifest(clean) == ctx["clean_manifest"], "惡意環境測試修改了乾淨檢出"
        assert not selftest_dirs(ctx["tmp_hostile"]), "惡意環境測試留下暫存目錄"
    return "全套通過（%.1fs）；DB/代理 canary 0 連線、PYTHONPATH 陷阱 0 命中" % elapsed


@case("--url 保持原語意：直接測指定後端、不建臨時後端、繞過環境代理")
def case_explicit_url(ctx):
    with DummyHealth() as health, TcpCanary() as proxy_canary:
        env = clean_base_env()
        env["TMPDIR"] = str(ctx["tmp_url"])
        env.update({
            "http_proxy": "http://127.0.0.1:%d" % proxy_canary.port,
            "HTTP_PROXY": "http://127.0.0.1:%d" % proxy_canary.port,
            "no_proxy": "",
            "NO_PROXY": "",
        })
        url = "http://127.0.0.1:%d" % health.port
        code, out, elapsed = run_monitor(
            ctx["python"], ctx["clean"],
            ["--plain", "--url", url, "--only", "健康檢查"], env, timeout=60)
        assert code == 0, "--url 健康檢查失敗（exit %s）\n%s" % (code, out[-2000:])
        assert ("測試目標：%s" % url) in out, "應印出明確的 --url 測試目標\n%s" % out[-1200:]
        assert health.hits >= 1, "--url 指定的後端沒有收到健康檢查"
        assert proxy_canary.count == 0, "顯式 --url 的本地請求也應繞過環境代理"
        assert not selftest_dirs(ctx["tmp_url"]), "--url 模式不應建立臨時後端目錄"
    return "--url 命中指定後端 %d 次；未建立臨時後端；代理 canary 0 連線" % health.hits


# ────────────────────────────── 主程式 ──────────────────────────────

def main():
    if not MONITOR.is_file():
        print("找不到 monitor-tests.py：%s" % MONITOR)
        return 2

    python = find_backend_python()
    work = Path(tempfile.mkdtemp(prefix="p1-01-selftest-"))
    clean = work / "clean-checkout"
    clean.mkdir()
    for name in ("tmp-default", "tmp-hostile", "tmp-port", "tmp-url", "tmp-free-port"):
        (work / name).mkdir()
    clean_existed = False
    baseline = business_snapshot(ROOT)
    try:
        make_clean_checkout(clean)
        clean_existed = True
        CTX.update({
            "python": python,
            "work": work,
            "clean": clean,
            "module": load_monitor_module(),
            "tmp_default": work / "tmp-default",
            "tmp_hostile": work / "tmp-hostile",
            "tmp_port": work / "tmp-port",
            "tmp_url": work / "tmp-url",
            "tmp_free_port": work / "tmp-free-port",
            "clean_manifest": code_manifest(clean),
        })
        print("P1-01 隔離自檢｜python=%s" % python)
        print("乾淨檢出副本：%s（%d 個檔案）" % (clean, len(CTX["clean_manifest"])))
        print("倉庫業務資料基線：%s" % baseline)

        failures = []
        for name, func in CASES:
            started = time.time()
            print("\n▶ %s" % name)
            try:
                evidence = func(CTX)
                print("  ✓ %.2fs — %s" % (time.time() - started, evidence or ""))
            except Exception:
                failures.append(name)
                print("  ✗ %.2fs" % (time.time() - started))
                traceback.print_exc()

        assert business_snapshot(ROOT) == baseline, "自檢改變了倉庫實際業務資料！"
        assert not selftest_dirs(work), "自檢工作目錄有殘留：%s" % selftest_dirs(work)

        print("\n" + "=" * 66)
        if failures:
            print("P1-01 自檢失敗 %d 項：" % len(failures))
            for name in failures:
                print("  - %s" % name)
            return 1
        print("P1-01 自檢全部通過（%d 項）；倉庫業務資料基線未變。" % len(CASES))
        return 0
    finally:
        if clean_existed:
            before = business_snapshot(ROOT)
            if before != baseline:
                print("警告：倉庫業務資料在清理前已變動：%r → %r" % (baseline, before))
        shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
