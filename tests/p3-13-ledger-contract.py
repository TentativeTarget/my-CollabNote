#!/usr/bin/env python3
"""P3-13 ledger HTTP contract tests.

The suite is deliberately black-box: it starts a fresh backend in a runtime
directory inside this copy and talks to it through HTTP/SSE.  JSON runs never
receive database settings from the caller's environment.  MySQL is opt-in and
requires a separately provisioned, empty test database whose name starts with
``p3_13_test_``.

JSON run (copy the backend and this test into the project's .local directory,
create a fresh run directory there, then opt in explicitly):
    P3_13_CONTRACT_ISOLATED=1
    P3_13_CONTRACT_RUN_ROOT=<absolute fresh directory below that .local copy>
    /usr/local/bin/python3 tests/p3-13-ledger-contract.py

The original Git checkout is refused, and ROOT/RUN_ROOT must both resolve
below a .local directory.  Each backend process receives a brand-new runtime
directory and an environment with COLLABNOTE_* and PYTHONPATH removed, then
explicit JSON storage, 127.0.0.1 and its own port.  MySQL mode below is the
only opt-in exception to JSON storage and still uses the same .local-only
environment.

MySQL run (all five variables are required):
    P3_13_MYSQL_TEST_ACK=1
    P3_13_MYSQL_TEST_HOST=127.0.0.1
    P3_13_MYSQL_TEST_PORT=<temporary instance port>
    P3_13_MYSQL_TEST_USER=<temporary instance user>
    P3_13_MYSQL_TEST_PASSWORD=<temporary instance password>
    P3_13_MYSQL_TEST_DATABASE=p3_13_test_<unique>
    python3 tests/p3-13-ledger-contract.py --storage mysql

This is intentionally not a test of the packaged application and never reads
the real CollabNote data files or uses the production database.
"""

from __future__ import annotations

import argparse
import http.client
import json
import os
from pathlib import Path
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest


ROOT = Path(__file__).resolve().parent.parent
RUN_ROOT = Path(os.environ.get("P3_13_CONTRACT_RUN_ROOT") or (ROOT / ".test-run")).resolve()
BACKEND_FILES = ("server.py", "database.py", "ledger_service.py", "schema.sql")
REQUIRED_BACKEND_FILES = ("server.py", "database.py", "schema.sql")
PASSWORD = "p3-13-contract-test"
OUTSIDER = "outsider13"
ACCOUNT_NAMES = ("owner13", "admin13", "editor13", "viewer13", OUTSIDER, "newbie13")
_MISSING = object()


def info(message):
    print("  # " + message, flush=True)


class BackendServer:
    """A backend subprocess with fresh storage and no inherited CollabNote env."""

    def __init__(self, storage):
        if storage not in ("json", "mysql"):
            raise RuntimeError("storage must be json or mysql")
        if storage == "mysql":
            self.mysql_config = validate_mysql_test_database()
        else:
            self.mysql_config = None
        RUN_ROOT.mkdir(parents=True, exist_ok=True)
        self.runtime_dir = Path(tempfile.mkdtemp(prefix="%s-" % storage, dir=str(RUN_ROOT)))
        for name in BACKEND_FILES:
            source = ROOT / name
            if source.is_file():
                shutil.copy2(source, self.runtime_dir / name)
        for name in REQUIRED_BACKEND_FILES:
            if not (self.runtime_dir / name).is_file():
                raise RuntimeError("missing backend dependency in copy: %s" % name)

        self.port = free_port()
        env = {
            key: value for key, value in os.environ.items()
            if not key.startswith("COLLABNOTE_")
            and key not in ("PYTHONPATH", "ELECTRON_RUN_AS_NODE")
        }
        env.update({
            "COLLABNOTE_HOST": "127.0.0.1",
            "COLLABNOTE_PORT": str(self.port),
            "COLLABNOTE_MONITOR_WINDOW": "0",
            "COLLABNOTE_LOG_STDOUT": "0",
            "PYTHONUNBUFFERED": "1",
        })
        if storage == "json":
            env["COLLABNOTE_STORAGE"] = "json"
        else:
            config = self.mysql_config
            env.update({
                "COLLABNOTE_STORAGE": "mysql",
                "COLLABNOTE_DB_HOST": config["host"],
                "COLLABNOTE_DB_PORT": str(config["port"]),
                "COLLABNOTE_DB_USER": config["user"],
                "COLLABNOTE_DB_PASSWORD": config["password"],
                "COLLABNOTE_DB_NAME": config["database"],
            })

        self.log_path = self.runtime_dir / "server.log"
        self._log_handle = self.log_path.open("wb")
        try:
            self.process = subprocess.Popen(
                [sys.executable, str(self.runtime_dir / "server.py"), str(self.port)],
                cwd=str(self.runtime_dir), env=env, stdout=self._log_handle,
                stderr=subprocess.STDOUT, start_new_session=True,
            )
        except Exception:
            self._log_handle.close()
            raise
        self._log_handle.close()
        self._wait_ready()

    def log_tail(self, lines=80):
        try:
            content = self.log_path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError as error:
            return "cannot read server log: %s" % error
        return "\n".join(content[-lines:]) or "(empty server log)"

    def _wait_ready(self):
        banner = "Notes API listening on http://127.0.0.1:%d" % self.port
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            if self.process.poll() is not None:
                raise RuntimeError("backend exited %s:\n%s" % (self.process.returncode, self.log_tail()))
            try:
                seen = banner in self.log_path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                seen = False
            if seen:
                try:
                    response = get_json(self.port, "GET", "/api/health")
                except OSError:
                    response = None
                if response is not None and response.status == 200 and self.process.poll() is None:
                    return
            time.sleep(0.05)
        raise RuntimeError("backend startup timeout:\n%s" % self.log_tail())

    def stop(self):
        process = getattr(self, "process", None)
        if process is None:
            return
        if process.poll() is None:
            try:
                os.killpg(process.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                process.wait(timeout=5)
        if os.environ.get("P3_13_KEEP_RUNTIME") != "1":
            shutil.rmtree(self.runtime_dir, ignore_errors=True)


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def validate_mysql_test_database():
    """Refuse to run MySQL tests unless the caller explicitly names a clean test DB."""
    required = (
        "P3_13_MYSQL_TEST_HOST",
        "P3_13_MYSQL_TEST_PORT",
        "P3_13_MYSQL_TEST_USER",
        "P3_13_MYSQL_TEST_PASSWORD",
        "P3_13_MYSQL_TEST_DATABASE",
    )
    missing = [name for name in required if name not in os.environ]
    if missing:
        raise RuntimeError(
            "MySQL mode refused; missing explicit test-database variables: %s"
            % ", ".join(missing))
    if os.environ.get("P3_13_MYSQL_TEST_ACK") != "1":
        raise RuntimeError(
            "MySQL mode refused; set P3_13_MYSQL_TEST_ACK=1 only for a disposable test database")
    database = os.environ["P3_13_MYSQL_TEST_DATABASE"]
    if not re.fullmatch(r"p3_13_test_[a-z0-9_]{3,48}", database):
        raise RuntimeError(
            "MySQL mode refused; database must be named p3_13_test_<lowercase suffix>, got %r"
            % database)
    try:
        port = int(os.environ["P3_13_MYSQL_TEST_PORT"])
    except ValueError as error:
        raise RuntimeError("P3_13_MYSQL_TEST_PORT must be an integer") from error
    config = {
        "host": os.environ["P3_13_MYSQL_TEST_HOST"],
        "port": port,
        "user": os.environ["P3_13_MYSQL_TEST_USER"],
        "password": os.environ["P3_13_MYSQL_TEST_PASSWORD"],
        "database": database,
    }
    try:
        import pymysql
        connection = pymysql.connect(
            host=config["host"], port=port, user=config["user"],
            password=config["password"], database=database, charset="utf8mb4",
            cursorclass=pymysql.cursors.DictCursor, connect_timeout=5,
        )
        try:
            with connection.cursor() as cursor:
                cursor.execute("SELECT DATABASE() AS db, @@port AS port, @@datadir AS datadir")
                row = cursor.fetchone()
                cursor.execute(
                    "SELECT COUNT(*) AS count FROM information_schema.tables WHERE table_schema=%s",
                    (database,),
                )
                table_count = cursor.fetchone()["count"]
        finally:
            connection.close()
    except Exception as error:
        raise RuntimeError(
            "MySQL test database preflight failed for %s:%s/%s: %s"
            % (config["host"], port, database, error)) from error
    if row["db"] != database:
        raise RuntimeError("MySQL session is not using the named test database")
    if int(row["port"]) != port:
        raise RuntimeError("MySQL @@port does not match the requested port")
    if int(table_count) != 0:
        raise RuntimeError(
            "MySQL mode refused; test database %s is not empty (%s tables)" % (database, table_count))
    info("MySQL preflight OK: %s:%s/%s, empty; datadir=%s"
         % (config["host"], port, database, row["datadir"]))
    config["datadir"] = row["datadir"]
    return config


class ApiResponse:
    def __init__(self, status, body, headers, raw):
        self.status = status
        self.body = body
        self.headers = headers
        self.raw = raw


def get_json(port, method, path, token=None, payload=_MISSING, raw_body=None):
    """One HTTP request without proxies or automatic redirects."""
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=8)
    headers = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = "Bearer " + token
    body = None
    if raw_body is not None:
        body = raw_body
        headers["Content-Type"] = "application/json"
    elif payload is not _MISSING:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    try:
        connection.request(method, path, body=body, headers=headers)
        response = connection.getresponse()
        raw = response.read()
        parsed = None
        if raw:
            try:
                parsed = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                parsed = None
        return ApiResponse(response.status, parsed, dict(response.getheaders()), raw)
    finally:
        connection.close()


class EventStream:
    """Collect the JSON payloads from one real /api/events SSE connection."""

    def __init__(self, port, token):
        self.port = port
        self.closed = False
        self.events = []
        self.condition = threading.Condition()
        self.error = None
        self.connected = threading.Event()
        # The SSE socket legitimately idles between mutations; close() interrupts
        # the blocking read when the test tears its subscriptions down.
        self.connection = http.client.HTTPConnection("127.0.0.1", port, timeout=600)
        self.connection.request("GET", "/api/events", headers={
            "Authorization": "Bearer " + token,
            "Accept": "text/event-stream",
        })
        self.response = self.connection.getresponse()
        if self.response.status != 200:
            raw = self.response.read().decode("utf-8", "replace")
            self.connection.close()
            raise RuntimeError("SSE subscribe failed (%s): %s" % (self.response.status, raw))
        self.thread = threading.Thread(target=self._read, name="sse-reader", daemon=True)
        self.thread.start()
        if not self.connected.wait(5):
            error = self.error
            self.close()
            raise RuntimeError("SSE connection did not become ready: %s" % error)

    def _read(self):
        try:
            while not self.closed:
                raw_line = self.response.readline()
                if not raw_line:
                    break
                line = raw_line.decode("utf-8", "replace").rstrip("\r\n")
                if line.startswith(":"):
                    if "connected" in line:
                        self.connected.set()
                    continue
                if not line.startswith("data:"):
                    continue
                event = json.loads(line[len("data:"):].strip())
                with self.condition:
                    self.events.append(event)
                    self.condition.notify_all()
        except Exception as error:
            if not self.closed:
                self.error = error
                self.connected.set()

    def has_matching(self, ledger_id=None):
        with self.condition:
            return any(ledger_id is None or event.get("ledgerId") == ledger_id
                       for event in self.events)

    def drain(self):
        with self.condition:
            events = list(self.events)
            self.events.clear()
            return events

    def close(self):
        self.closed = True
        try:
            self.response.close()
        except Exception:
            pass
        try:
            self.connection.close()
        except Exception:
            pass
        self.thread.join(timeout=2)


def transaction_keys(row):
    return set(row)


class LedgerContractTests(unittest.TestCase):
    maxDiff = None

    @classmethod
    def setUpClass(cls):
        cls.storage = STORAGE
        cls.server = BackendServer(cls.storage)
        cls.port = cls.server.port
        cls.users = {}
        for name in ACCOUNT_NAMES:
            response = cls.api("POST", "/api/auth/register",
                               payload={"username": name, "password": PASSWORD})
            if response.status != 201 or not isinstance(response.body, dict) or "token" not in response.body:
                raise AssertionError("register %s: %s %r\n%s"
                                     % (name, response.status, response.body, cls.server.log_tail()))
            cls.users[name] = response.body
        cls.ledgers_made = 0

    @classmethod
    def tearDownClass(cls):
        server = getattr(cls, "server", None)
        if server is not None:
            server.stop()

    @classmethod
    def api(cls, method, path, actor=None, payload=_MISSING, raw_body=None):
        token = cls.users[actor]["token"] if actor else None
        try:
            return get_json(cls.port, method, path, token=token, payload=payload, raw_body=raw_body)
        except (OSError, http.client.HTTPException) as error:
            raise AssertionError("HTTP %s %s failed: %s\n%s"
                                 % (method, path, error, cls.server.log_tail())) from error

    def setUp(self):
        self.streams = []

    def tearDown(self):
        for stream in self.streams:
            stream.close()
        for stream in self.streams:
            self.assertIsNone(stream.error, "SSE reader error: %r" % stream.error)

    def token(self, actor):
        return self.users[actor]["token"]

    def sid(self, actor):
        return self.users[actor]["sid"]

    def create_ledger(self, name="契约账本", actor="owner13", payload=None):
        if payload is None:
            payload = {"name": name, "icon": "fa-book", "budget": 120.5}
        response = self.api("POST", "/api/ledgers", actor, payload)
        self.assertEqual(response.status, 201, response.raw)
        self.assertEqual(set(response.body), {"id", "name"})
        self.assertIsInstance(response.body["id"], int)
        self.assertIsInstance(response.body["name"], str)
        return response.body["id"]

    def invite(self, ledger_id, actor, username, role, expect=200):
        response = self.api("POST", "/api/ledgers/%s/members" % ledger_id, actor,
                            {"username": username, "role": role})
        self.assertEqual(response.status, expect, response.raw)
        return response

    def team(self, name="角色契约账本"):
        ledger_id = self.create_ledger(name)
        self.invite(ledger_id, "owner13", "admin13", "admin")
        self.invite(ledger_id, "owner13", "editor13", "editor")
        self.invite(ledger_id, "owner13", "viewer13", "viewer")
        return ledger_id

    def add_txn(self, ledger_id, actor="owner13", **changes):
        payload = {
            "type": "expense", "amount": 10, "category": "餐饮",
            "note": "契约交易",
        }
        payload.update(changes)
        response = self.api("POST", "/api/ledgers/%s/transactions" % ledger_id, actor, payload)
        self.assertEqual(response.status, 201, response.raw)
        self.assertEqual(set(response.body), {"id"})
        return response.body["id"]

    def open_stream(self, actor):
        stream = EventStream(self.port, self.token(actor))
        self.streams.append(stream)
        return stream

    def assert_mutation_events(self, streams, ledger_id, expected, sid, timeout=3.0):
        """Exactly one ledger-changed event to each expected stream and no others."""
        expected = set(expected)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if all(stream.has_matching(ledger_id) for name, stream in streams.items()
                   if name in expected):
                break
            time.sleep(0.02)
        time.sleep(0.15)
        received = {}
        for name, stream in streams.items():
            received[name] = stream.drain()
        wanted = {"type": "ledger-changed", "ledgerId": ledger_id, "sid": sid}
        for name, events in received.items():
            if name in expected:
                self.assertEqual(events, [wanted], "%s did not receive exactly one event: %r"
                                 % (name, events))
            else:
                self.assertEqual(events, [], "%s unexpectedly received %r" % (name, events))

    # ───────────────────────── auth and empty-ledger contract ─────────────────────────

    def test_01_unauthenticated_and_route_errors(self):
        for method, path, payload in (
            ("GET", "/api/ledgers", _MISSING),
            ("POST", "/api/ledgers", {}),
            ("GET", "/api/ledgers/1/transactions", _MISSING),
            ("GET", "/api/ledgers/1/members", _MISSING),
            ("GET", "/api/ledgers/1/history", _MISSING),
            ("GET", "/api/ledgers/1/settlement", _MISSING),
            ("POST", "/api/ledgers/1/transactions", {"amount": 1}),
            ("POST", "/api/ledgers/1/members", {"username": "admin13", "role": "viewer"}),
            ("POST", "/api/ledgers/1/restore", {"historyId": 1}),
        ):
            response = self.api(method, path, payload=payload)
            self.assertEqual((response.status, response.body),
                             (401, {"error": "Authentication required"}), (method, path))

        response = self.api("GET", "/api/ledgers/not-an-int/transactions", "owner13")
        self.assertEqual((response.status, response.body),
                         (400, {"error": "Invalid ledger id"}))
        response = self.api("GET", "/api/ledgers/1", "owner13")
        self.assertEqual((response.status, response.body), (404, {"error": "Not found"}))
        response = self.api("GET", "/api/not-ledgers", "owner13")
        self.assertEqual((response.status, response.body), (404, {"error": "Not found"}))

    def test_02_owner_reads_empty_ledger_and_response_shapes(self):
        response = self.api("POST", "/api/ledgers", "owner13",
                            {"name": "  空账本  ", "icon": "fa-book", "budget": 120.5})
        self.assertEqual(response.status, 201)
        self.assertEqual(set(response.body), {"id", "name"})
        self.assertEqual(response.body["name"], "空账本")
        ledger_id = response.body["id"]

        listed = self.api("GET", "/api/ledgers", "owner13")
        self.assertEqual(listed.status, 200, listed.raw)
        self.assertIsInstance(listed.body, list)
        row = next(item for item in listed.body if item["id"] == ledger_id)
        self.assertEqual(set(row), {"id", "name", "icon", "budget", "owner", "role"})
        self.assertEqual(row["name"], "空账本")
        self.assertEqual(row["icon"], "fa-book")
        self.assertEqual(row["budget"], 120.5)
        self.assertEqual(row["owner"], "owner13")
        self.assertEqual(row["role"], "owner")

        for suffix in ("transactions", "history"):
            result = self.api("GET", "/api/ledgers/%s/%s" % (ledger_id, suffix), "owner13")
            self.assertEqual((result.status, result.body), (200, []), suffix)

        members = self.api("GET", "/api/ledgers/%s/members" % ledger_id, "owner13")
        self.assertEqual(members.status, 200)
        self.assertEqual(set(members.body), {"members", "myRole"})
        self.assertEqual(members.body["myRole"], "owner")
        self.assertEqual(len(members.body["members"]), 1)
        self.assertEqual(members.body["members"][0]["username"], "owner13")
        self.assertEqual(members.body["members"][0]["role"], "owner")
        self.assertIsInstance(members.body["members"][0], dict)

        settlement = self.api("GET", "/api/ledgers/%s/settlement" % ledger_id, "owner13")
        self.assertEqual((settlement.status, settlement.body),
                         (200, {"transfers": [], "start": None, "end": None}))
        ranged = self.api(
            "GET", "/api/ledgers/%s/settlement?start=2099-01-01&end=2099-01-31" % ledger_id,
            "viewer13")
        self.assertEqual(ranged.status, 403)
        self.assertEqual(ranged.body, {"error": "沒有這項權限"})
        ranged_owner = self.api(
            "GET", "/api/ledgers/%s/settlement?start=2099-01-01&end=2099-01-31" % ledger_id,
            "owner13")
        self.assertEqual((ranged_owner.status, ranged_owner.body),
                         (200, {"transfers": [], "start": "2099-01-01", "end": "2099-01-31"}))

    # ───────────────────────── transaction contract ─────────────────────────

    def test_03_transaction_create_read_update(self):
        ledger_id = self.team()
        response = self.api("POST", "/api/ledgers/%s/transactions" % ledger_id, "editor13", {
            "type": "expense", "amount": 12.5, "category": "餐饮", "note": "午餐",
            "paidBy": "viewer13", "splitMembers": ["owner13", OUTSIDER, "viewer13"],
        })
        self.assertEqual(response.status, 201, response.raw)
        self.assertEqual(set(response.body), {"id"})
        txn_id = response.body["id"]

        listed = self.api("GET", "/api/ledgers/%s/transactions" % ledger_id, "viewer13")
        self.assertEqual(listed.status, 200, listed.raw)
        self.assertEqual(len(listed.body), 1)
        txn = listed.body[0]
        self.assertTrue(
            {"id", "type", "amount", "category", "note", "occurredAt",
             "createdBy", "paidBy", "splitMembers"}.issubset(txn))
        self.assertTrue(set(txn).issubset({
            "id", "type", "amount", "category", "note", "occurredAt",
            "createdBy", "paidBy", "splitMembers", "deleted_at", "deleted",
        }), set(txn))
        self.assertEqual(txn["id"], txn_id)
        self.assertEqual(txn["type"], "expense")
        self.assertEqual(txn["amount"], 12.5)
        self.assertEqual(txn["category"], "餐饮")
        self.assertEqual(txn["note"], "午餐")
        self.assertEqual(txn["createdBy"], "editor13")
        self.assertEqual(txn["paidBy"], "viewer13")
        self.assertEqual(txn["splitMembers"], ["owner13", "viewer13"])
        self.assertIsInstance(txn["occurredAt"], str)

        updated = self.api(
            "PUT", "/api/ledgers/%s/transactions/%s" % (ledger_id, txn_id), "editor13", {
                "note": "午餐改", "category": "交通", "amount": "20.25",
                "type": "income", "splitMembers": ["admin13"],
            })
        self.assertEqual((updated.status, updated.body), (200, {"updated": txn_id}))
        changed = self.api("GET", "/api/ledgers/%s/transactions" % ledger_id, "editor13").body[0]
        self.assertEqual(changed["note"], "午餐改")
        self.assertEqual(changed["category"], "交通")
        self.assertEqual(changed["amount"], 20.25)
        self.assertEqual(changed["type"], "income")
        self.assertEqual(changed["splitMembers"], ["admin13"])
        self.assertEqual(changed["createdBy"], "editor13")
        self.assertEqual(changed["paidBy"], "viewer13")

        for bad_amount in ("abc", 0):
            failed = self.api(
                "PUT", "/api/ledgers/%s/transactions/%s" % (ledger_id, txn_id), "editor13",
                {"amount": bad_amount})
            self.assertEqual((failed.status, failed.body),
                             (400, {"error": "資料不合法或交易不存在"}), bad_amount)
        empty_change = self.api(
            "PUT", "/api/ledgers/%s/transactions/%s" % (ledger_id, txn_id), "editor13", {})
        self.assertEqual((empty_change.status, empty_change.body),
                         (400, {"error": "沒有要修改的內容"}))
        bad_id = self.api(
            "PUT", "/api/ledgers/%s/transactions/not-an-int" % ledger_id, "editor13",
            {"note": "x"})
        self.assertEqual((bad_id.status, bad_id.body),
                         (400, {"error": "Invalid transaction id"}))

    def test_04_transaction_input_validation_and_no_partial_write(self):
        ledger_id = self.team()
        for payload, expected in (
            ({}, {"error": "金額必須大於 0"}),
            ({"amount": 0}, {"error": "金額必須大於 0"}),
            ({"amount": "abc"}, {"error": "金額格式不正確"}),
        ):
            response = self.api(
                "POST", "/api/ledgers/%s/transactions" % ledger_id, "editor13", payload)
            self.assertEqual((response.status, response.body), (400, expected), payload)
        self.assertEqual(
            self.api("GET", "/api/ledgers/%s/transactions" % ledger_id, "owner13").body, [])

        normalized = self.api(
            "POST", "/api/ledgers/%s/transactions" % ledger_id, "editor13", {
                "type": "transfer", "amount": "-2.50", "category": " ",
                "note": "  首尾空白  ", "paidBy": "viewer13",
            })
        self.assertEqual(normalized.status, 201, normalized.raw)
        stored = self.api("GET", "/api/ledgers/%s/transactions" % ledger_id, "owner13").body[0]
        self.assertEqual(stored["type"], "expense")
        self.assertEqual(stored["amount"], 2.5)
        self.assertEqual(stored["category"], "其他")
        self.assertEqual(stored["note"], "首尾空白")
        self.assertEqual(stored["createdBy"], "editor13")
        self.assertEqual(stored["paidBy"], "viewer13")
        self.assertEqual(stored["splitMembers"], [])

    # ───────────────────────── role matrix ─────────────────────────

    def test_05_viewer_is_read_only(self):
        ledger_id = self.team()
        txn_id = self.add_txn(ledger_id)
        for suffix in ("transactions", "members", "history", "settlement"):
            response = self.api("GET", "/api/ledgers/%s/%s" % (ledger_id, suffix), "viewer13")
            self.assertEqual(response.status, 200, (suffix, response.raw))
        members = self.api("GET", "/api/ledgers/%s/members" % ledger_id, "viewer13")
        self.assertEqual(members.body["myRole"], "viewer")

        forbidden = (
            ("POST", "/api/ledgers/%s/transactions" % ledger_id, {"amount": 1}),
            ("PUT", "/api/ledgers/%s/transactions/%s" % (ledger_id, txn_id), {"note": "x"}),
            ("PUT", "/api/ledgers/%s" % ledger_id, {"name": "x"}),
            ("DELETE", "/api/ledgers/%s/transactions/%s" % (ledger_id, txn_id), _MISSING),
            ("POST", "/api/ledgers/%s/members" % ledger_id,
             {"username": "newbie13", "role": "viewer"}),
            ("DELETE", "/api/ledgers/%s/members/editor13" % ledger_id, _MISSING),
            ("DELETE", "/api/ledgers/%s" % ledger_id, _MISSING),
        )
        for method, path, payload in forbidden:
            response = self.api(method, path, "viewer13", payload)
            self.assertEqual((response.status, response.body),
                             (403, {"error": "沒有這項權限"}), (method, path))
        restore = self.api("POST", "/api/ledgers/%s/restore" % ledger_id, "viewer13",
                           {"historyId": 1})
        self.assertEqual((restore.status, restore.body),
                         (403, {"error": "只有擁有者可以復原"}))
        still = self.api("GET", "/api/ledgers/%s/transactions" % ledger_id, "viewer13").body
        self.assertEqual([item["id"] for item in still], [txn_id])
        still_members = self.api("GET", "/api/ledgers/%s/members" % ledger_id, "viewer13").body
        self.assertEqual({item["username"]: item["role"] for item in still_members["members"]},
                         {"owner13": "owner", "admin13": "admin",
                          "editor13": "editor", "viewer13": "viewer"})

    def test_06_editor_can_write_edit_not_manage(self):
        ledger_id = self.team()
        txn_id = self.add_txn(ledger_id, "owner13")
        edit = self.api(
            "PUT", "/api/ledgers/%s/transactions/%s" % (ledger_id, txn_id), "editor13",
            {"note": "编辑可改"})
        self.assertEqual((edit.status, edit.body), (200, {"updated": txn_id}))
        added = self.api("POST", "/api/ledgers/%s/transactions" % ledger_id, "editor13",
                         {"type": "income", "amount": 5, "category": "工资"})
        self.assertEqual(added.status, 201, added.raw)
        self.assertEqual(
            self.api("GET", "/api/ledgers/%s/members" % ledger_id, "editor13").body["myRole"],
            "editor")
        forbidden = (
            ("PUT", "/api/ledgers/%s" % ledger_id, {"name": "x"}),
            ("DELETE", "/api/ledgers/%s/transactions/%s" % (ledger_id, txn_id), _MISSING),
            ("POST", "/api/ledgers/%s/members" % ledger_id,
             {"username": "newbie13", "role": "viewer"}),
            ("DELETE", "/api/ledgers/%s/members/viewer13" % ledger_id, _MISSING),
            ("DELETE", "/api/ledgers/%s" % ledger_id, _MISSING),
        )
        for method, path, payload in forbidden:
            response = self.api(method, path, "editor13", payload)
            self.assertEqual((response.status, response.body),
                             (403, {"error": "沒有這項權限"}), (method, path))
        restore = self.api("POST", "/api/ledgers/%s/restore" % ledger_id, "editor13",
                           {"historyId": 1})
        self.assertEqual((restore.status, restore.body),
                         (403, {"error": "只有擁有者可以復原"}))

    def test_07_admin_can_manage_but_only_owner_restores_or_grants_admin(self):
        ledger_id = self.team()
        txn_id = self.add_txn(ledger_id)
        updated = self.api("PUT", "/api/ledgers/%s" % ledger_id, "admin13",
                           {"name": "管理员更名", "budget": 88})
        self.assertEqual((updated.status, updated.body), (200, {"updated": ledger_id}))
        updated_txn = self.api(
            "PUT", "/api/ledgers/%s/transactions/%s" % (ledger_id, txn_id), "admin13",
            {"note": "管理员修改"})
        self.assertEqual((updated_txn.status, updated_txn.body), (200, {"updated": txn_id}))
        deleted_txn = self.api(
            "DELETE", "/api/ledgers/%s/transactions/%s" % (ledger_id, txn_id), "admin13")
        self.assertEqual((deleted_txn.status, deleted_txn.body), (200, {"deleted": txn_id}))

        granted = self.invite(ledger_id, "admin13", "viewer13", "admin", expect=403)
        self.assertEqual(granted.body, {"error": "只有擁有者能授予管理權限"})
        roles = self.api("GET", "/api/ledgers/%s/members" % ledger_id, "admin13").body["members"]
        self.assertEqual({item["username"]: item["role"] for item in roles}["viewer13"], "viewer")

        invited = self.invite(ledger_id, "admin13", "newbie13", "viewer")
        self.assertEqual(set(invited.body), {"members"})
        self.assertIn("newbie13", {item["username"] for item in invited.body["members"]})
        removed = self.api("DELETE", "/api/ledgers/%s/members/newbie13" % ledger_id, "admin13")
        self.assertEqual(removed.status, 200, removed.raw)
        self.assertEqual(set(removed.body), {"members"})
        self.assertNotIn("newbie13", {item["username"] for item in removed.body["members"]})

        restore = self.api("POST", "/api/ledgers/%s/restore" % ledger_id, "admin13",
                           {"historyId": 1})
        self.assertEqual((restore.status, restore.body),
                         (403, {"error": "只有擁有者可以復原"}))

        deletable = self.team("管理员可删账本")
        deleted = self.api("DELETE", "/api/ledgers/%s" % deletable, "admin13")
        self.assertEqual((deleted.status, deleted.body), (200, {"deleted": deletable}))
        listed = self.api("GET", "/api/ledgers", "admin13")
        self.assertNotIn(deletable, [item["id"] for item in listed.body])

    # ───────────────────────── members ─────────────────────────

    def test_08_member_list_validation_and_changes(self):
        ledger_id = self.team()
        listed = self.api("GET", "/api/ledgers/%s/members" % ledger_id, "owner13")
        self.assertEqual(listed.status, 200)
        self.assertEqual({item["username"]: item["role"] for item in listed.body["members"]},
                         {"owner13": "owner", "admin13": "admin",
                          "editor13": "editor", "viewer13": "viewer"})
        for item in listed.body["members"]:
            self.assertIsInstance(item, dict)
            self.assertIn("username", item)
            self.assertIn("role", item)

        for payload, expected in (
            ({"username": "newbie13", "role": "owner"}, (400, {"error": "權限不合法"})),
            ({"username": "newbie13", "role": "superuser"}, (400, {"error": "權限不合法"})),
            ({"username": "owner13", "role": "viewer"}, (403, {"error": "不能變更擁有者權限"})),
            ({"username": "ghostp313", "role": "viewer"}, (404, {"error": "找不到該使用者"})),
        ):
            response = self.api(
                "POST", "/api/ledgers/%s/members" % ledger_id, "owner13", payload)
            self.assertEqual((response.status, response.body), expected, payload)

        added = self.invite(ledger_id, "owner13", OUTSIDER, "viewer")
        self.assertEqual(set(added.body), {"members"})
        self.assertEqual({item["username"]: item["role"] for item in added.body["members"]}[OUTSIDER],
                         "viewer")
        outsider_read = self.api("GET", "/api/ledgers/%s/transactions" % ledger_id, OUTSIDER)
        self.assertEqual((outsider_read.status, outsider_read.body), (200, []))
        admin_promote = self.invite(ledger_id, "admin13", OUTSIDER, "editor")
        self.assertIn(OUTSIDER, {item["username"] for item in admin_promote.body["members"]})
        self.assertEqual({item["username"]: item["role"]
                          for item in admin_promote.body["members"]}[OUTSIDER], "editor")
        owner_remove = self.api(
            "DELETE", "/api/ledgers/%s/members/owner13" % ledger_id, "owner13")
        self.assertEqual((owner_remove.status, owner_remove.body),
                         (404, {"error": "對方不在名單中或為擁有者"}))
        removed = self.api(
            "DELETE", "/api/ledgers/%s/members/%s" % (ledger_id, OUTSIDER), "admin13")
        self.assertEqual(removed.status, 200)
        self.assertEqual(set(removed.body), {"members"})
        self.assertNotIn(OUTSIDER, {item["username"] for item in removed.body["members"]})
        after_remove = self.api("GET", "/api/ledgers/%s/transactions" % ledger_id, OUTSIDER)
        self.assertEqual((after_remove.status, after_remove.body),
                         (403, {"error": "沒有這項權限"}))

    # ───────────────────────── history / restore ─────────────────────────

    def test_09_transaction_delete_history_read_and_owner_restore(self):
        ledger_id = self.team()
        txn_id = self.add_txn(ledger_id)
        deleted = self.api(
            "DELETE", "/api/ledgers/%s/transactions/%s" % (ledger_id, txn_id), "admin13")
        self.assertEqual((deleted.status, deleted.body), (200, {"deleted": txn_id}))
        self.assertEqual(
            self.api("GET", "/api/ledgers/%s/transactions" % ledger_id, "owner13").body, [])
        deleted_rows = self.api(
            "GET", "/api/ledgers/%s/transactions?deleted=1" % ledger_id, "owner13")
        self.assertEqual(deleted_rows.status, 200)
        self.assertEqual([row["id"] for row in deleted_rows.body], [txn_id])
        self.assertTrue(
            deleted_rows.body[0].get("deleted") is True
            or bool(deleted_rows.body[0].get("deleted_at")))
        nonowner_deleted = self.api(
            "GET", "/api/ledgers/%s/transactions?deleted=1" % ledger_id, "viewer13")
        self.assertEqual((nonowner_deleted.status, nonowner_deleted.body), (200, []))

        history = self.api("GET", "/api/ledgers/%s/history" % ledger_id, "viewer13")
        self.assertEqual(history.status, 200, history.raw)
        entries = [item for item in history.body
                   if item.get("action") == "delete"
                   and item.get("entityType") == "transaction"
                   and item.get("entityId") == txn_id]
        self.assertEqual(len(entries), 1)
        entry = entries[0]
        self.assertEqual(set(entry),
                         {"id", "action", "entityType", "entityId", "snapshot", "actor", "createdAt"})
        self.assertEqual(entry["actor"], "admin13")
        self.assertIsInstance(entry["snapshot"], dict)
        self.assertIsInstance(entry["createdAt"], str)
        history_id = entry["id"]

        for actor in ("admin13", "editor13", "viewer13"):
            denied = self.api("POST", "/api/ledgers/%s/restore" % ledger_id, actor,
                              {"historyId": history_id})
            self.assertEqual((denied.status, denied.body),
                             (403, {"error": "只有擁有者可以復原"}), actor)
        missing = self.api("POST", "/api/ledgers/%s/restore" % ledger_id, "owner13", {})
        self.assertEqual((missing.status, missing.body), (400, {"error": "Invalid history id"}))
        unknown = self.api("POST", "/api/ledgers/%s/restore" % ledger_id, "owner13",
                           {"historyId": 9999999})
        self.assertEqual((unknown.status, unknown.body),
                         (404, {"error": "記錄不存在或無法復原"}))
        restored = self.api("POST", "/api/ledgers/%s/restore" % ledger_id, "owner13",
                            {"historyId": history_id})
        self.assertEqual((restored.status, restored.body), (200, {"restored": history_id}))
        visible = self.api("GET", "/api/ledgers/%s/transactions" % ledger_id, "owner13")
        self.assertEqual([row["id"] for row in visible.body], [txn_id])

    # ───────────────────────── settlement ─────────────────────────

    def test_10_settlement_result_and_date_echo(self):
        ledger_id = self.team()
        self.add_txn(ledger_id, "owner13", amount=30, paidBy="owner13",
                     splitMembers=["owner13", "editor13", "viewer13"])
        result = self.api("GET", "/api/ledgers/%s/settlement" % ledger_id, "viewer13")
        self.assertEqual(result.status, 200, result.raw)
        self.assertEqual(set(result.body), {"transfers", "start", "end"})
        self.assertIsNone(result.body["start"])
        self.assertIsNone(result.body["end"])
        self.assertEqual(result.body["transfers"], [
            {"from": "editor13", "to": "owner13", "amount": 10.0},
            {"from": "viewer13", "to": "owner13", "amount": 10.0},
        ])
        ranged = self.api(
            "GET",
            "/api/ledgers/%s/settlement?start=2099-01-01&end=2099-01-31" % ledger_id,
            "owner13")
        self.assertEqual((ranged.status, ranged.body),
                         (200, {"transfers": [], "start": "2099-01-01", "end": "2099-01-31"}))

    # ───────────────────────── malformed JSON and route boundaries ─────────────────────────

    def test_11_malformed_json_and_invalid_ids(self):
        bad = self.api("POST", "/api/ledgers", "owner13", raw_body=b"[]")
        self.assertEqual((bad.status, bad.body),
                         (400, {"error": "请求内容必须是合法的 JSON 物件"}))
        ledger_id = self.team()
        unknown = self.api(
            "GET", "/api/ledgers/99999999/transactions", "owner13")
        self.assertEqual((unknown.status, unknown.body),
                         (403, {"error": "沒有這項權限"}))
        invalid_id = self.api(
            "GET", "/api/ledgers/not-a-number/transactions", "owner13")
        self.assertEqual((invalid_id.status, invalid_id.body),
                         (400, {"error": "Invalid ledger id"}))
        invalid_txn = self.api(
            "DELETE", "/api/ledgers/%s/transactions/not-a-number" % ledger_id, "admin13")
        self.assertEqual((invalid_txn.status, invalid_txn.body),
                         (400, {"error": "Invalid transaction id"}))
        bad_method_route = self.api("PUT", "/api/ledgers/%s/not-a-route" % ledger_id, "owner13",
                                    {"note": "x"})
        self.assertEqual((bad_method_route.status, bad_method_route.body),
                         (404, {"error": "Not found"}))

    # ───────────────────────── events ─────────────────────────

    def test_12_sse_recipient_payload_and_no_event_on_failures(self):
        ledger_id = self.team()
        streams = {name: self.open_stream(name)
                   for name in ("owner13", "admin13", "editor13", "viewer13", OUTSIDER)}
        for stream in streams.values():
            self.assertEqual(stream.drain(), [])

        self.create_ledger("创建无事件")
        for stream in streams.values():
            self.assertEqual(stream.drain(), [], "creating a ledger must not emit")

        denied = self.api("POST", "/api/ledgers/%s/transactions" % ledger_id, "viewer13",
                          {"amount": 1})
        self.assertEqual(denied.status, 403)
        self.assert_mutation_events(streams, ledger_id, set(), "")

        txn = self.add_txn(ledger_id, "editor13", amount=8)
        self.assert_mutation_events(
            streams, ledger_id, {"owner13", "admin13", "editor13", "viewer13"},
            self.sid("editor13"))

        invited = self.invite(ledger_id, "owner13", OUTSIDER, "viewer")
        self.assertEqual(invited.status, 200)
        self.assert_mutation_events(streams, ledger_id, {OUTSIDER}, self.sid("owner13"))

        removed = self.api(
            "DELETE", "/api/ledgers/%s/members/%s" % (ledger_id, OUTSIDER), "admin13")
        self.assertEqual(removed.status, 200)
        self.assert_mutation_events(streams, ledger_id, {OUTSIDER}, self.sid("admin13"))

        changed = self.api("PUT", "/api/ledgers/%s" % ledger_id, "owner13",
                           {"budget": 55})
        self.assertEqual(changed.status, 200)
        self.assert_mutation_events(
            streams, ledger_id, {"owner13", "admin13", "editor13", "viewer13"},
            self.sid("owner13"))

        updated = self.api(
            "PUT", "/api/ledgers/%s/transactions/%s" % (ledger_id, txn), "admin13",
            {"note": "事件修改"})
        self.assertEqual(updated.status, 200)
        self.assert_mutation_events(
            streams, ledger_id, {"owner13", "admin13", "editor13", "viewer13"},
            self.sid("admin13"))

        deleted = self.api(
            "DELETE", "/api/ledgers/%s/transactions/%s" % (ledger_id, txn), "admin13")
        self.assertEqual(deleted.status, 200)
        self.assert_mutation_events(
            streams, ledger_id, {"owner13", "admin13", "editor13", "viewer13"},
            self.sid("admin13"))

        gone = self.api("DELETE", "/api/ledgers/%s" % ledger_id, "owner13")
        self.assertEqual(gone.status, 200)
        self.assert_mutation_events(
            streams, ledger_id, {"owner13", "admin13", "editor13", "viewer13"},
            self.sid("owner13"))


    def test_13_owner_role_protected(self):
        for actor, target in [('admin13', 'owner13'), ('admin13', 'OWNER13'), ('owner13', 'OWNER13')]:
            ledger = '/api/ledgers/%s' % self.team()
            stream = self.open_stream('viewer13')
            response = self.api('POST', ledger + '/members', actor, {'username': target, 'role': 'viewer'})
            with self.subTest(actor=actor, target=target):
                self.assertEqual(response.status, 403)
                self.assertEqual(self.api('GET', ledger + '/members', 'owner13').body['myRole'], 'owner')
                time.sleep(0.2)
                self.assertEqual(stream.drain(), [])
            stream.close()

    def test_14_only_current_deletion_can_restore(self):
        ledger_id = self.team()
        ledger = '/api/ledgers/%s' % ledger_id
        txn = ledger + '/transactions/%s' % self.add_txn(ledger_id)
        stream = self.open_stream('viewer13')
        history = lambda: self.api('GET', ledger + '/history', 'owner13').body
        restore = lambda entry: self.api('POST', ledger + '/restore', 'owner13', {'historyId': entry})
        self.assertEqual(self.api('DELETE', txn, 'admin13').status, 200)
        self.assert_mutation_events({'viewer13': stream}, ledger_id, {'viewer13'}, self.sid('admin13'))
        first = history()[0]['id']
        self.assertEqual(restore(first).status, 200)
        self.assert_mutation_events({'viewer13': stream}, ledger_id, {'viewer13'}, self.sid('owner13'))
        after = history()
        with self.subTest('one restore history'):
            self.assertEqual(len(after), 2)
            self.assertEqual(after[0]['action'], 'restore')
        with self.subTest('repeat restore'):
            self.assertEqual(restore(first).status, 404)
            self.assertEqual(history(), after)
            self.assert_mutation_events({'viewer13': stream}, ledger_id, set(), '')
        stream.drain()
        self.assertEqual(self.api('DELETE', txn, 'admin13').status, 200)
        self.assert_mutation_events({'viewer13': stream}, ledger_id, {'viewer13'}, self.sid('admin13'))
        second = history()[0]['id']
        before = history()
        for invalid in [first] + [e['id'] for e in before if e['action'] == 'restore']:
            with self.subTest(invalid=invalid):
                self.assertEqual(restore(invalid).status, 404)
                self.assertEqual(history(), before)
                self.assert_mutation_events({'viewer13': stream}, ledger_id, set(), '')
        self.assertEqual(restore(second).status, 200)
        self.assert_mutation_events({'viewer13': stream}, ledger_id, {'viewer13'}, self.sid('owner13'))

    def test_16_storage_guards_and_legacy_history(self):
        sys.path.insert(0, str(ROOT))
        from database import JsonLedgerStore, MySQLStorage, LedgerStore
        ledger_id = self.team()
        ledger = '/api/ledgers/%s' % ledger_id
        txn_id = self.add_txn(ledger_id, actor='editor13', paidBy='viewer13', splitMembers=['editor13', 'viewer13'])
        if self.storage == 'json':
            store = JsonLedgerStore(self.server.runtime_dir)
        else:
            store = LedgerStore(MySQLStorage(self.server.mysql_config))
        for alias in ('owner13', 'OWNER13'):
            self.assertFalse(store.set_member_role(ledger_id, alias, 'viewer'))
            self.assertEqual(store.role_of(ledger_id, 'owner13'), 'owner')
        members = self.api('GET', ledger + '/members', 'owner13').body['members']
        for member in members:
            self.assertEqual(set(member), {'username', 'role', 'displayName', 'title', 'avatarUrl'})
            self.assertIsInstance(member['displayName'], str)
            self.assertIsInstance(member['title'], str)
        path = ledger + '/transactions'
        rows = self.api('GET', path, 'owner13').body
        self.assertIs(rows[0]['deleted'], False)
        self.assertIsNone(rows[0]['deleted_at'])
        self.assertEqual(self.api('DELETE', path + '/' + str(txn_id), 'owner13').status, 200)
        rows = self.api('GET', path + '?deleted=1', 'owner13').body
        self.assertIs(rows[0]['deleted'], True)
        self.assertIsInstance(rows[0]['deleted_at'], str)
        current = store.list_history(ledger_id)[0]
        snapshot = current['snapshot']
        self.assertEqual(snapshot['createdBy'], 'editor13')
        self.assertEqual(snapshot['paidBy'], 'viewer13')
        self.assertEqual(snapshot['paid_by'], 'viewer13')
        self.assertEqual(snapshot['split_members'], ['editor13', 'viewer13'])
        if self.storage == 'json':
            records = store._all()
            record = store._find(records, ledger_id)
            legacy = {'paidBy': 'viewer13', 'splitMembers': ['editor13'], 'occurredAt': '2020-01-02T03:04:05', 'deleted_at': None}
            next_id = current['id'] + 1
            record['history'].insert(0, dict(current, id=next_id, entityType='ledger', snapshot=legacy))
            store._write(records)
        else:
            with store.storage.connection() as conn:
                with conn.cursor() as cursor:
                    uid = store._uid(cursor, 'viewer13')
                    legacy = {'paid_by': uid, 'split_members': '["editor13"]', 'occurred_at': '2020-01-02T03:04:05'}
                    cursor.execute("INSERT INTO ledger_history (ledger_id, action, entity_type, entity_id, snapshot, actor_id) VALUES (%s, 'delete', 'ledger', %s, %s, %s)", (ledger_id, txn_id, json.dumps(legacy), uid))
                    next_id = cursor.lastrowid
                    for paid in (uid, None):
                        old = dict(legacy, paid_by=paid)
                        cursor.execute("INSERT INTO ledger_history (ledger_id, action, entity_type, entity_id, snapshot, actor_id) VALUES (%s, 'delete', 'transaction', %s, %s, %s)", (ledger_id, txn_id + 1000000, json.dumps(old), uid))
                conn.commit()
            old_rows = [h for h in store.list_history(ledger_id) if h['entityId'] == txn_id + 1000000]
            self.assertEqual([h['snapshot']['paidBy'] for h in old_rows], [None, 'viewer13'])
            self.assertEqual(old_rows[0]['snapshot']['splitMembers'], ['editor13'])
            self.assertEqual(old_rows[0]['snapshot']['occurredAt'], legacy['occurred_at'])
            with store.storage.connection() as conn:
                with conn.cursor() as cursor:
                    cursor.execute('SELECT snapshot FROM ledger_history WHERE id=%s', (old_rows[1]['id'],))
                    self.assertEqual(json.loads(cursor.fetchone()['snapshot']), legacy)
        prior = store.list_history(ledger_id)
        stream = self.open_stream('viewer13')
        self.assertEqual(self.api('POST', ledger + '/restore', 'owner13', {'historyId': next_id}).status, 404)
        self.assertEqual(store.list_history(ledger_id), prior)
        self.assert_mutation_events({'viewer13': stream}, ledger_id, set(), '')

    def test_15_deleted_ledger_denies_access(self):
        ledger_id = self.team()
        ledger = '/api/ledgers/%s' % ledger_id
        txn = ledger + '/transactions/%s' % self.add_txn(ledger_id)
        self.assertEqual(self.api('DELETE', ledger, 'owner13').status, 200)
        for method, path, payload in [('GET', '/members', None), ('GET', '/transactions', None), ('GET', '/history', None), ('GET', '/settlement', None), ('PUT', '', {'name': 'x'}), ('DELETE', '', None), ('POST', '/members', {'username': OUTSIDER}), ('DELETE', '/members/viewer13', None), ('POST', '/transactions', {'amount': 1}), ('PUT', txn[len(ledger):], {'note': 'x'}), ('DELETE', txn[len(ledger):], None), ('POST', '/restore', {'historyId': 1})]:
            for actor in ['owner13', 'admin13', 'editor13', 'viewer13', None]:
                with self.subTest(method=method, path=path, actor=actor):
                    self.assertEqual(self.api(method, ledger + path, actor, payload).status, 403 if actor else 401)


def parse_args():
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--storage", choices=("json", "mysql"), default="json")
    known, remainder = parser.parse_known_args()
    return known, remainder


def require_isolated_environment():
    """Refuse any checkout/data directory outside the explicit .local sandbox."""
    if (ROOT / ".git").exists():
        raise SystemExit(
            "refusing to run in the original Git checkout; copy the backend and "
            "this test into an isolated directory first")
    if ".local" not in ROOT.parts:
        raise SystemExit(
            "refusing to run: the copied backend/test must resolve inside a .local directory")
    if ".local" not in RUN_ROOT.parts or not RUN_ROOT.is_relative_to(ROOT):
        raise SystemExit(
            "refusing to run: P3_13_CONTRACT_RUN_ROOT must be a fresh directory "
            "inside the copied backend below .local")
    if os.environ.get("P3_13_CONTRACT_ISOLATED") != "1":
        raise SystemExit(
            "refusing to run: set P3_13_CONTRACT_ISOLATED=1 after making an "
            "isolated copy below .local")


if __name__ == "__main__":
    require_isolated_environment()
    known, remainder = parse_args()
    STORAGE = known.storage
    if STORAGE == "mysql":
        print("P3-13 contract tests: explicit isolated MySQL mode", flush=True)
    else:
        print("P3-13 contract tests: isolated JSON mode", flush=True)
    try:
        unittest.main(argv=[sys.argv[0]] + remainder, verbosity=2)
    finally:
        try:
            RUN_ROOT.rmdir()
        except OSError:
            pass
