# SPDX-License-Identifier: AGPL-3.0-or-later
"""Unit tests of the bridge to IngeTrazo (engine/appbridge.py) with a fake
``scripts/ingetrazo_mcp.py`` in a temporary app folder (no container, no
IngeTrazo needed):

    python -m unittest discover -s tests -p "test_*.py"
"""
from __future__ import annotations

import os
import sys
import tempfile
import textwrap
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from engine import appbridge, folders  # noqa: E402

#: A stand-in for IngeTrazo's client script: the names the engine needs,
#: a bridge that answers from a table the test fills, and a child process
#: that is a real, short-lived ``sleep``.
FAKE_SCRIPT = textwrap.dedent('''
    import subprocess, sys
    HOST = "127.0.0.1"
    PORT = None
    OPERATION_TIMEOUT = 60.0
    DISCOVERY_TIMEOUT = 0.5
    TOOLS = []
    INSTRUCTIONS = ""
    _child = None
    #: Filled by the test: tool -> reply, or an exception to raise.
    REPLIES = {}
    #: Every bridge request: (endpoint, tool, args, document id, timeouts).
    SEEN = []

    def handle(msg):
        SEEN.append(("handle", msg))
        if "id" not in msg:
            return None
        return {"jsonrpc": "2.0", "id": msg["id"], "result": {"method": msg.get("method")}}

    def _bridge(endpoint, tool, args, document_id=None):
        SEEN.append((dict(endpoint), tool, dict(args), document_id,
                     (OPERATION_TIMEOUT, DISCOVERY_TIMEOUT)))
        reply = REPLIES.get(tool, {"ok": True, "result": {}})
        if isinstance(reply, BaseException):
            raise reply
        return reply

    def _start_child(argv):
        global _child
        SEEN.append(("start", list(argv)))
        _child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        return 4321
''')

DOCS = {"ok": True, "result": {"documents": [
    {"instance_id": "inst-1", "document_id": "doc-7", "path": "/data/a.igz"}]}}


class AppDir:
    """A temporary IngeTrazo checkout with the fake client script."""

    def __init__(self, script: str = FAKE_SCRIPT) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        (root / "scripts").mkdir()
        (root / "scripts" / "ingetrazo_mcp.py").write_text(script, "utf-8")
        self.patch = mock.patch.object(appbridge, "APP_DIR", root)

    def __enter__(self):
        self.patch.start()
        return self

    def __exit__(self, *exc):
        self.patch.stop()
        self.tmp.cleanup()


_names = iter(range(1_000_000))


def new_app() -> appbridge.App:
    """An App with a fresh copy of the fake script (own globals)."""
    return appbridge.App(f"fake_mcp_{next(_names)}")


class LoadTest(unittest.TestCase):
    def test_too_old_an_ingetrazo_is_named(self):
        script = FAKE_SCRIPT.replace("def _start_child", "def _not_start_child")
        with AppDir(script), self.assertRaisesRegex(RuntimeError, "_start_child.*too old"):
            new_app()

    def test_missing_script(self):
        with AppDir() as d:
            (Path(d.tmp.name) / "scripts" / "ingetrazo_mcp.py").unlink()
            with self.assertRaises((RuntimeError, OSError)):
                new_app()

    def test_discovery_timeout_is_raised_for_one_app(self):
        with AppDir():
            app = new_app()
            self.assertEqual(app.mcp.DISCOVERY_TIMEOUT, 10.0)

    def test_ai_timeout_raises_the_bridge_limit(self):
        with AppDir(), mock.patch.dict(os.environ, {"INGETRAZO_AI_TIMEOUT": "600"}):
            self.assertEqual(new_app().mcp.OPERATION_TIMEOUT, 630.0)
        with AppDir(), mock.patch.dict(os.environ, {"INGETRAZO_AI_TIMEOUT": "5"}):
            self.assertEqual(new_app().mcp.OPERATION_TIMEOUT, 60.0)    # never lowered

    def test_each_app_has_its_own_copy(self):
        with AppDir():
            a, b = new_app(), new_app()
            a.mcp.PORT = 1
            self.assertIsNone(b.mcp.PORT)


class AiTimeoutTest(unittest.TestCase):
    def test_values(self):
        for raw, want in (("", None), ("0", None), ("-3", None), ("abc", None),
                          (" 90 ", 90.0), ("1.5", 1.5)):
            with mock.patch.dict(os.environ, {"INGETRAZO_AI_TIMEOUT": raw}):
                self.assertEqual(appbridge.ai_timeout(), want, raw)


class EnvFlagTest(unittest.TestCase):
    def test_values(self):
        for raw, default, want in ((None, True, True), ("", False, False), ("  ", True, True),
                                   ("1", False, True), ("TRUE", False, True), ("on", False, True),
                                   ("yes", False, True), ("0", True, False), ("no", True, False),
                                   ("maybe", True, False)):
            env = {} if raw is None else {"X_FLAG": raw}
            with mock.patch.dict(os.environ, env, clear=False):
                if raw is None:
                    os.environ.pop("X_FLAG", None)
                self.assertEqual(appbridge.env_flag("X_FLAG", default), want, (raw, default))


class InitialModelTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.data = Path(self.tmp.name).resolve()
        (self.data / "m.igz").write_bytes(b"x")
        self.saved = folders.DATA_DIR, folders.FOLDERS
        folders.DATA_DIR = self.data
        folders.FOLDERS = folders.parse("", data_dir=self.data)

    def tearDown(self):
        folders.DATA_DIR, folders.FOLDERS = self.saved
        self.tmp.cleanup()

    def test_none_without_the_variable(self):
        with mock.patch.dict(os.environ, {"INGETRAZO_MODEL": "  "}):
            self.assertIsNone(appbridge.initial_model())

    def test_inside_the_data_folder_only(self):
        with mock.patch.dict(os.environ, {"INGETRAZO_MODEL": "m.igz"}):
            self.assertEqual(appbridge.initial_model(), self.data / "m.igz")
        with mock.patch.dict(os.environ, {"INGETRAZO_MODEL": "../../etc/passwd"}):
            with self.assertRaises(PermissionError):
                appbridge.initial_model()
        with mock.patch.dict(os.environ, {"INGETRAZO_MODEL": "missing.igz"}):
            with self.assertRaises(FileNotFoundError):
                appbridge.initial_model()


class AppTest(unittest.TestCase):
    """start, call, handle and probe against the fake script."""

    def setUp(self):
        self.dir = AppDir().__enter__()
        self.app = new_app()
        self.mcp = self.app.mcp
        # The watcher would end the test process when the child ends.
        self.watch = mock.patch.object(appbridge.App, "_watch_child", lambda self: None)
        self.watch.start()

    def tearDown(self):
        self.watch.stop()
        child = getattr(self.mcp, "_child", None)
        if child is not None and child.poll() is None:
            child.kill()
            child.wait()
        self.dir.__exit__()

    def test_not_alive_before_start(self):
        self.assertFalse(self.app.alive())
        self.assertEqual(self.app.probe(900), (503, {"status": "starting"}))

    def test_start_arguments(self):
        self.app.start(Path("/data/a.igz"), allow_save=True, save_format="ifc")
        self.assertEqual(self.mcp.SEEN[0], ("start", [
            "--headless", "--ai-bridge", "--open", "/data/a.igz",
            "--allow-save", "--save-format", "ifc"]))
        self.assertEqual(self.mcp.PORT, 4321)
        self.assertTrue(self.app.alive())

    def test_render_engine_never_saves(self):
        self.app.start(None, allow_save=False)
        self.assertEqual(self.mcp.SEEN[0], ("start", ["--headless", "--ai-bridge"]))

    def test_alive_follows_the_child(self):
        self.app.start(None, allow_save=False)
        self.mcp._child.kill()
        self.mcp._child.wait()
        self.assertFalse(self.app.alive())
        self.assertEqual(self.app.probe(900), (503, {"status": "ingetrazo not running"}))

    def test_list_documents_is_not_addressed(self):
        self.app.start(None, allow_save=False)
        self.mcp.REPLIES["list_documents"] = DOCS
        self.assertEqual(self.app.call("list_documents"), DOCS)
        endpoint, tool, _, doc, _ = self.mcp.SEEN[-1]
        self.assertEqual((tool, doc, endpoint), ("list_documents", None,
                                                 {"host": "127.0.0.1", "port": 4321}))

    def test_other_tools_name_the_open_document(self):
        self.app.start(None, allow_save=False)
        self.mcp.REPLIES["list_documents"] = DOCS
        self.mcp.REPLIES["list_sheets"] = {"ok": True, "result": {"sheets": ["A"]}}
        reply = self.app.call("list_sheets", {"x": 1})
        self.assertEqual(reply, {"ok": True, "result": {"sheets": ["A"]}})
        endpoint, tool, args, doc, _ = self.mcp.SEEN[-1]
        self.assertEqual((tool, args, doc), ("list_sheets", {"x": 1}, "doc-7"))
        self.assertEqual(endpoint["instance_id"], "inst-1")

    def test_no_document_open(self):
        self.app.start(None, allow_save=False)
        self.mcp.REPLIES["list_documents"] = {"ok": True, "result": {"documents": []}}
        self.assertEqual(self.app.call("list_sheets"),
                         {"ok": False, "error": "IngeTrazo has no document open"})

    def test_a_failed_listing_is_passed_on(self):
        self.app.start(None, allow_save=False)
        self.mcp.REPLIES["list_documents"] = {"ok": False, "error": "boom"}
        self.assertEqual(self.app.call("list_sheets"), {"ok": False, "error": "boom"})

    def test_timeout_applies_to_one_call_only(self):
        self.app.start(None, allow_save=False)
        self.mcp.REPLIES["list_documents"] = DOCS
        self.app.call("export_pdf", {"path": "/cache/x.pdf"}, timeout=7.0)
        self.assertEqual(self.mcp.SEEN[-1][4], (7.0, 7.0))
        self.assertEqual((self.mcp.OPERATION_TIMEOUT, self.mcp.DISCOVERY_TIMEOUT), (60.0, 10.0))
        # Also when the bridge fails.
        self.mcp.REPLIES["export_pdf"] = OSError("gone")
        with self.assertRaises(OSError):
            self.app.call("export_pdf", {}, timeout=3.0)
        self.assertEqual((self.mcp.OPERATION_TIMEOUT, self.mcp.DISCOVERY_TIMEOUT), (60.0, 10.0))
        self.assertIsNone(self.app.busy_since)

    def test_handle(self):
        self.assertEqual(self.app.handle({"jsonrpc": "2.0", "id": 3, "method": "tools/list"}),
                         {"jsonrpc": "2.0", "id": 3, "result": {"method": "tools/list"}})
        self.assertIsNone(self.app.handle({"jsonrpc": "2.0", "method": "notifications/x"}))
        self.assertIsNone(self.app.busy_since)

    def test_one_request_at_a_time(self):
        """The bridge has one slot: calls from several threads never overlap."""
        self.app.start(None, allow_save=False)
        active, peak = [0], [0]
        lock = threading.Lock()
        original = self.mcp._bridge

        def slow(*a, **kw):
            with lock:
                active[0] += 1
                peak[0] = max(peak[0], active[0])
            time.sleep(0.02)
            with lock:
                active[0] -= 1
            return original(*a, **kw)

        self.mcp._bridge = slow
        self.mcp.REPLIES["list_documents"] = DOCS
        threads = [threading.Thread(target=self.app.call, args=("list_sheets",))
                   for _ in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(10)
        self.assertEqual(peak[0], 1)

    def test_probe_ok_and_bridge_errors(self):
        self.app.start(None, allow_save=False)
        self.mcp.REPLIES["list_documents"] = DOCS
        self.assertEqual(self.app.probe(900), (200, {"status": "ok"}))
        self.mcp.REPLIES["list_documents"] = {"ok": False, "error": "x"}
        self.assertEqual(self.app.probe(900), (503, {"status": "bridge error"}))
        self.mcp.REPLIES["list_documents"] = ConnectionRefusedError("refused")
        status, body = self.app.probe(900)
        self.assertEqual((status, body["status"]), (503, "bridge not answering"))
        self.assertFalse(self.app.lock.locked())

    def test_probe_while_busy_then_blocked(self):
        self.app.start(None, allow_save=False)
        # A long call holds the lock: the probe does not wait for it.
        self.app.lock = mock.Mock()
        self.app.lock.acquire.return_value = False
        self.app.busy_since = time.monotonic() - 30
        status, body = self.app.probe(900)
        self.assertEqual((status, body["status"]), (200, "busy"))
        self.assertGreaterEqual(body["busy_seconds"], 30)
        status, body = self.app.probe(10)
        self.assertEqual((status, body["status"]), (503, "blocked"))
        self.app.lock.acquire.assert_called_with(timeout=2.0)
        self.app.lock.release.assert_not_called()


class WatchChildTest(unittest.TestCase):
    def test_container_ends_with_the_childs_code(self):
        with AppDir():
            app = new_app()
            child = mock.Mock()
            child.wait.return_value = 3
            app.mcp._child = child
            with mock.patch.object(appbridge.os, "_exit") as exit_:
                app._watch_child()
            exit_.assert_called_once_with(3)
            child.wait.return_value = 0          # a clean exit still restarts
            with mock.patch.object(appbridge.os, "_exit") as exit_:
                app._watch_child()
            exit_.assert_called_once_with(1)


if __name__ == "__main__":
    unittest.main()
