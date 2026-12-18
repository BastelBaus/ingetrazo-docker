# SPDX-License-Identifier: AGPL-3.0-or-later
"""Security tests of the engine's API (engine/server.py): the shared
secret, the tool allow list, the confinement of file paths and malformed
requests. No container needed:

    python -m unittest discover -s tests -p "test_*.py"
"""
from __future__ import annotations

import http.client
import json
import os
import sys
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from engine import server as engine_server  # noqa: E402
from tests.test_engine import TOKEN, FakeApp  # noqa: E402


class PathConfinementTest(unittest.TestCase):
    """``check``: what a holder of the secret may read and write."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name).resolve()
        self.data, self.cache, self.outside = root / "data", root / "cache", root / "outside"
        for d in (self.data, self.cache, self.outside):
            d.mkdir()
        (self.outside / "secret.igz").write_bytes(b"x")
        # A sibling whose name starts like the data folder's.
        (root / "data-evil").mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def check(self, tool, args, mode="render"):
        return engine_server.check(tool, args, self.data, self.cache, mode)

    def test_traversal_is_refused(self):
        for mode in ("render", "mcp"):
            for raw in (f"{self.data}/../outside/secret.igz",
                        f"{self.data}/sub/../../outside/secret.igz",
                        f"{self.data}-evil/a.igz",
                        "/etc/passwd", "/", "", "a.igz", "../data/a.igz"):
                self.assertIsNotNone(self.check("open_document", {"path": raw}, mode),
                                     (mode, raw))

    def test_symlinks_out_of_the_data_folder_are_refused(self):
        link = self.data / "link.igz"
        try:
            link.symlink_to(self.outside / "secret.igz")
            (self.data / "dir").symlink_to(self.outside, target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("no symlinks here")
        for mode in ("render", "mcp"):
            self.assertIsNotNone(self.check("open_document", {"path": str(link)}, mode))
            self.assertIsNotNone(self.check("import_file",
                                            {"path": str(self.data / "dir" / "secret.igz")},
                                            mode))
        self.assertIsNotNone(self.check("save_document",
                                        {"path": str(self.data / "dir" / "x.igz")}, "mcp"))
        # A link inside the cache that points into the data folder: the
        # render engine still writes only below the cache.
        (self.cache / "up").symlink_to(self.data, target_is_directory=True)
        self.assertIsNotNone(self.check("export_pdf", {"path": str(self.cache / "up" / "x.pdf")}))

    def test_paths_must_be_strings(self):
        for raw in (None, 1, ["/data/a.igz"], {"p": 1}, True):
            self.assertIsNotNone(self.check("open_document", {"path": raw}), raw)
            self.assertIsNotNone(self.check("export_pdf", {"path": raw}), raw)
            self.assertIsNotNone(self.check("import_file", {"path": raw}, "mcp"), raw)

    def test_args_must_be_an_object(self):
        for args in (["x"], "x", 3, None):
            for mode in ("render", "mcp"):
                self.assertIn("args", self.check("list_sheets", args, mode) or "", (mode, args))

    def test_render_engine_allow_list(self):
        for tool in ("save_document", "import_file", "query_model", "close_document",
                     "shutdown", "Shutdown", "RUN_PYTHON", "", "list_sheets "):
            self.assertIn("not available", self.check(tool, {}) or "", tool)
        for tool in engine_server.ENGINE_TOOLS - engine_server.WRITE_TOOLS \
                - engine_server.READ_TOOLS:
            self.assertIsNone(self.check(tool, {}), tool)

    def test_render_engine_writes_below_the_cache_only(self):
        for tool in engine_server.WRITE_TOOLS & engine_server.ENGINE_TOOLS:
            self.assertIsNone(self.check(tool, {"path": str(self.cache / "s" / "x")}), tool)
            self.assertIsNotNone(self.check(tool, {"path": str(self.data / "x")}), tool)
            self.assertIsNotNone(self.check(tool, {"path": str(self.outside / "x")}), tool)
        # Without a path only the tools that answer with the image itself.
        for tool in ("render_sheet", "screenshot", "export_view"):
            self.assertIsNone(self.check(tool, {}), tool)
            self.assertIsNone(self.check(tool, {}, "mcp"), tool)
        for tool in ("export_pdf", "export_file"):
            self.assertIsNotNone(self.check(tool, {}), tool)
            self.assertIsNotNone(self.check(tool, {}, "mcp"), tool)

    def test_mcp_engine_writes_below_the_data_folder_only(self):
        for tool in engine_server.WRITE_TOOLS:
            self.assertIsNone(self.check(tool, {"path": str(self.data / "x")}, "mcp"), tool)
            self.assertIsNotNone(self.check(tool, {"path": str(self.cache / "x")}, "mcp"), tool)
        self.assertIsNone(self.check("save_document", {}, "mcp"))       # saved in place
        self.assertIsNotNone(self.check("export_pdf", {}, "mcp"))
        self.assertIn("not available", self.check("shutdown", {}, "mcp"))


class TokenTest(unittest.TestCase):
    def test_no_secret_no_engine(self):
        with mock.patch.dict(os.environ, {"ENGINE_TOKEN": "", "ENGINE_TOKEN_FILE": ""}):
            with self.assertRaisesRegex(SystemExit, "ENGINE_TOKEN"):
                engine_server._token()

    def test_short_secret_refused(self):
        with mock.patch.dict(os.environ, {"ENGINE_TOKEN": "x" * 15, "ENGINE_TOKEN_FILE": ""}):
            with self.assertRaisesRegex(SystemExit, "16"):
                engine_server._token()
        with mock.patch.dict(os.environ, {"ENGINE_TOKEN": "x" * 16, "ENGINE_TOKEN_FILE": ""}):
            self.assertEqual(engine_server._token(), "x" * 16)

    def test_short_secret_in_the_file_refused(self):
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "token"
            f.write_text("short\n")
            with mock.patch.dict(os.environ, {"ENGINE_TOKEN": "", "ENGINE_TOKEN_FILE": str(f)}):
                with self.assertRaises(SystemExit):
                    engine_server._token()

    def test_racing_engines_share_one_secret(self):
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "token"
            got: list[str] = []
            with mock.patch.dict(os.environ, {"ENGINE_TOKEN": "", "ENGINE_TOKEN_FILE": str(f)}):
                threads = [threading.Thread(
                    target=lambda: got.append(engine_server.engine_token(create=True)))
                    for _ in range(8)]
                for t in threads:
                    t.start()
                for t in threads:
                    t.join(10)
            self.assertEqual(len(got), 8)
            self.assertEqual(len(set(got)), 1)
            self.assertEqual(f.stat().st_mode & 0o777, 0o600)
            self.assertEqual([p.name for p in Path(d).iterdir()], ["token"])    # no leftovers

    def test_secret_is_random(self):
        with tempfile.TemporaryDirectory() as d:
            made = set()
            for i in range(3):
                env = {"ENGINE_TOKEN": "", "ENGINE_TOKEN_FILE": str(Path(d) / f"t{i}")}
                with mock.patch.dict(os.environ, env):
                    made.add(engine_server.engine_token(create=True))
            self.assertEqual(len(made), 3)
            self.assertTrue(all(len(t) == 64 for t in made))

    def test_mode(self):
        for raw, want in (("", "render"), ("RENDER", "render"), (" mcp ", "mcp")):
            with mock.patch.dict(os.environ, {"ENGINE_MODE": raw}):
                self.assertEqual(engine_server._mode(), want)
        with mock.patch.dict(os.environ, {"ENGINE_MODE": "admin"}):
            with self.assertRaisesRegex(SystemExit, "ENGINE_MODE"):
                engine_server._mode()


class HttpTest(unittest.TestCase):
    """Raw HTTP against the engine, with a fake IngeTrazo behind it."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name).resolve()
        self.data, self.cache = root / "data", root / "cache"
        self.data.mkdir()
        self.cache.mkdir()
        self.fake = FakeApp()
        self.patches = [
            mock.patch.object(engine_server, "app", self.fake, create=True),
            mock.patch.object(engine_server, "TOKEN", TOKEN),
            mock.patch.object(engine_server, "MODE", "mcp"),
            mock.patch.object(engine_server, "DATA_DIR", self.data),
            mock.patch.object(engine_server, "APP_REF", "IngeTrazo abc"),
            mock.patch.dict(os.environ, {"INGETRAZO_CACHE": str(self.cache)}),
        ]
        for p in self.patches:
            p.start()
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), engine_server.Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.port = self.server.server_address[1]

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        for p in reversed(self.patches):
            p.stop()
        self.tmp.cleanup()

    def request(self, method, path, body=b"", headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            conn.request(method, path, body=body, headers=headers or {})
            r = conn.getresponse()
            data = r.read()
            return r.status, dict(r.getheaders()), (json.loads(data) if data else None)
        finally:
            conn.close()

    def post(self, path, obj, auth=f"Bearer {TOKEN}", raw=None):
        body = raw if raw is not None else json.dumps(obj).encode()
        headers = {"Content-Type": "application/json"}
        if auth is not None:
            headers["Authorization"] = auth
        return self.request("POST", path, body, headers)

    def test_wrong_secrets_never_reach_ingetrazo(self):
        for auth in (None, "", "Bearer", "Bearer ", f"bearer {TOKEN}", f"Bearer  {TOKEN}",
                     f"Bearer {TOKEN} ", f"Bearer {TOKEN[:-1]}", f"Bearer {TOKEN}x",
                     f"Basic {TOKEN}", TOKEN, "Bearer " + "A" * 10000):
            for path in ("/call", "/rpc"):
                status, _, body = self.post(path, {"tool": "list_sheets", "jsonrpc": "2.0",
                                                   "id": 1, "method": "tools/list"}, auth=auth)
                self.assertEqual((status, body), (401, {"error": "unauthorized"}), (path, auth))
        self.assertEqual(self.fake.calls, [])

    def test_an_unread_body_is_no_second_request(self):
        """A refused request's body must not run as a request of its own on
        a kept-alive connection (HTTP desync)."""
        import socket
        inner = (f"POST /call HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer {TOKEN}\r\n"
                 'Content-Length: 22\r\n\r\n{"tool": "list_sheets"}')
        for head in ("POST /call HTTP/1.1\r\nAuthorization: Bearer wrong-0123456789abcdef\r\n",
                     "POST /nowhere HTTP/1.1\r\n"):
            raw = (f"{head}Host: x\r\nContent-Length: {len(inner)}\r\n\r\n{inner}").encode()
            with socket.create_connection(("127.0.0.1", self.port), timeout=3) as s:
                s.sendall(raw)
                got = b""
                try:
                    while chunk := s.recv(65536):
                        got += chunk
                except TimeoutError:            # kept open: the body was read as a request
                    pass
            self.assertEqual(got.count(b"HTTP/1."), 1, got)
        # A body on a GET, and a chunked body (the engine reads neither).
        for raw in ((f"GET /healthz HTTP/1.1\r\nHost: x\r\nContent-Length: {len(inner)}"
                     f"\r\n\r\n{inner}").encode(),
                    (f"POST /call HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer {TOKEN}\r\n"
                     f"Transfer-Encoding: chunked\r\n\r\n0\r\n\r\n{inner}").encode()):
            with socket.create_connection(("127.0.0.1", self.port), timeout=3) as s:
                s.sendall(raw)
                got = b""
                try:
                    while chunk := s.recv(65536):
                        got += chunk
                except TimeoutError:
                    pass
            self.assertEqual(got.count(b"HTTP/1."), 1, got)
        self.assertEqual(self.fake.calls, [])

    def test_keep_alive_still_works(self):
        import socket
        req = b"GET /healthz HTTP/1.1\r\nHost: x\r\n\r\n"
        with socket.create_connection(("127.0.0.1", self.port), timeout=1) as s:
            s.sendall(req * 3)
            got = b""
            try:
                while chunk := s.recv(65536):
                    got += chunk
            except TimeoutError:
                pass
        self.assertEqual(got.count(b"HTTP/1.1 200"), 3)

    def test_health_tells_nothing_secret(self):
        status, headers, body = self.request("GET", "/healthz")
        self.assertEqual(status, 200)
        self.assertEqual(set(body), {"status", "build", "instance"})
        self.assertNotIn(TOKEN, json.dumps(body))
        self.assertEqual(headers.get("Cache-Control"), "no-store")
        # Query strings do not change that.
        self.assertEqual(self.request("GET", "/healthz?token=x")[0], 200)

    def test_unknown_routes(self):
        for method, path in (("GET", "/call"), ("GET", "/rpc"), ("GET", "/"),
                             ("GET", "/../etc/passwd"), ("POST", "/healthz"),
                             ("POST", "/call/x"), ("POST", "/admin")):
            status, _, _ = self.request(method, path, b"{}",
                                        {"Authorization": f"Bearer {TOKEN}"})
            self.assertIn(status, (404, 501), (method, path))
        self.assertEqual(self.fake.calls, [])

    def test_body_limits(self):
        status, _, body = self.post("/call", None, raw=b"")
        self.assertEqual(status, 400)
        big = b'{"tool": "list_sheets", "args": {"x": "' + b"a" * engine_server.MAX_BODY + b'"}}'
        try:
            status, _, body = self.post("/call", None, raw=big)
            self.assertEqual((status, body), (400, {"error": "body missing or too large"}))
        except (BrokenPipeError, ConnectionResetError):
            pass        # refused and closed before all of it was sent: just as good
        status, _, body = self.post("/call", None, raw=b"{not json")
        self.assertEqual((status, body), (400, {"error": "body is not JSON"}))
        self.assertEqual(self.fake.calls, [])

    def test_malformed_calls(self):
        for obj in ([], ["list_sheets"], {"args": {}}, "x", 3,
                    {"tool": "list_sheets", "timeout": "soon"}):
            status, _, _ = self.post("/call", obj)
            self.assertEqual(status, 400, obj)
        status, _, body = self.post("/call", {"tool": "list_sheets", "args": ["x"]})
        self.assertEqual(status, 403)
        self.assertIn("args", body["error"])
        self.assertEqual(self.fake.calls, [])

    def test_rpc_checks_the_paths_too(self):
        status, _, body = self.post("/rpc", [{"jsonrpc": "2.0", "id": 1, "method": "ping"}])
        self.assertEqual(status, 400)
        for name, args in (("open_document", {"path": "/etc/passwd"}),
                           ("save_document", {"path": str(self.cache / "x.igz")}),
                           ("export_pdf", {"path": "/tmp/x.pdf"}),
                           ("shutdown", {}),
                           ("list_sheets", ["not", "an", "object"])):
            status, _, body = self.post("/rpc", {"jsonrpc": "2.0", "id": 9, "method": "tools/call",
                                                 "params": {"name": name, "arguments": args}})
            self.assertEqual(status, 200)
            self.assertTrue(body["result"]["isError"], name)
            self.assertEqual(body["id"], 9)
        self.assertEqual(self.fake.calls, [])

    def test_render_engine_has_no_rpc(self):
        with mock.patch.object(engine_server, "MODE", "render"):
            status, _, _ = self.post("/rpc", {"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
            self.assertEqual(status, 404)
            status, _, _ = self.post("/call", {"tool": "save_document", "args": {}})
            self.assertEqual(status, 403)
        self.assertEqual(self.fake.calls, [])

    def test_replies_are_not_cached(self):
        status, headers, _ = self.post("/call", {"tool": "list_sheets"})
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("Cache-Control"), "no-store")
        self.assertEqual(headers.get("Content-Type"), "application/json")

    def test_engine_down_for_rpc(self):
        self.fake.up = False
        status, _, _ = self.post("/rpc", {"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        self.assertEqual(status, 503)


@unittest.skipUnless(os.environ.get("FULL_TEST"), "slow: only in the full test (FULL_TEST=1)")
class LoadTest(HttpTest):
    """Many callers at once, good and bad: every good one answered, no bad
    one let through. (Runs HttpTest's tests once more, on the engine's own
    server class.)"""

    def setUp(self):
        super().setUp()
        # The engine's own server (its listen queue), not the plain one.
        self.server.shutdown()
        self.server.server_close()
        self.server = engine_server.Server(("127.0.0.1", 0), engine_server.Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.port = self.server.server_address[1]

    def test_many_callers(self):
        import concurrent.futures
        good = {"tool": "list_sheets", "args": {}}

        def one(i):
            if i % 3 == 0:
                return "bad", self.post("/call", good, auth="Bearer wrong-0123456789abcdef")[0]
            return "good", self.post("/call", good)[0]

        with concurrent.futures.ThreadPoolExecutor(32) as pool:
            results = list(pool.map(one, range(600)))
        self.assertEqual({s for kind, s in results if kind == "good"}, {200})
        self.assertEqual({s for kind, s in results if kind == "bad"}, {401})
        self.assertEqual(len(self.fake.calls), 400)


if __name__ == "__main__":
    unittest.main()
