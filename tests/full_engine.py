# SPDX-License-Identifier: AGPL-3.0-or-later
"""The long end-to-end checks of the full test (tests/full.sh starts the
engines): everything of IngeTrazo's example model rendered, files on disk
checked, and the container's own guard rails (read-only mounts, no root)
tried from inside.

    python tests/full_engine.py <mcp URL> <mcp token> <render URL> <render token> <work dir>

The mcp engine has /data read/write, /data/lib read-only and arco.igz
open; the render engine has /data read-only and /cache (<work dir>/cache).
"""
from __future__ import annotations

import json
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

MCP, MCP_TOKEN = sys.argv[1].rstrip("/"), sys.argv[2]
RENDER, RENDER_TOKEN = sys.argv[3].rstrip("/"), sys.argv[4]
WORK = Path(sys.argv[5])
TOKENS = {MCP: MCP_TOKEN, RENDER: RENDER_TOKEN}
MAGIC = {".png": b"\x89PNG", ".pdf": b"%PDF", ".glb": b"glTF"}
MARK = "@@full@@"


def post(base, path, body, timeout=900):
    req = urllib.request.Request(base + path, data=json.dumps(body).encode(), method="POST",
                                 headers={"Content-Type": "application/json",
                                          "Authorization": f"Bearer {TOKENS[base]}"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, json.loads(r.read() or b"null")
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read() or b"null")


def call(base, tool, args=None, ok=True):
    status, reply = post(base, "/call", {"tool": tool, "args": args or {}})
    assert status == 200, (tool, status, reply)
    if ok:
        assert reply.get("ok"), (tool, reply)
    return reply.get("result") or {} if ok else reply


def rpc(name, arguments):
    status, reply = post(MCP, "/rpc", {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                       "params": {"name": name, "arguments": arguments}})
    assert status == 200, (name, status, reply)
    return reply["result"]


def python(base, code):
    """Python in the engine; the lines it printed after MARK."""
    result = call(base, "run_python", {"code": code})
    out = result.get("stdout") or ""
    return [line[len(MARK):] for line in out.splitlines() if line.startswith(MARK)]


def magic(path: Path) -> None:
    assert path.is_file() and path.stat().st_size > 0, f"{path} missing or empty"
    want = MAGIC[path.suffix.lower()]
    assert path.read_bytes()[:len(want)] == want, f"{path} is no {path.suffix} file"


def check(name, fn):
    t0 = time.monotonic()
    fn()
    print(f"  ok  {name} ({time.monotonic() - t0:.1f}s)", flush=True)


def to_host(container_path: str) -> Path:
    """/cache/... in the render engine → the same file on this machine."""
    assert container_path.startswith("/cache/"), container_path
    return WORK / "cache" / container_path[len("/cache/"):]


def main():
    print("== render engine: every sheet, view and the 3D model of arco.igz")
    call(RENDER, "open_document", {"path": "/data/arco.igz", "discard_changes": True})
    listed = call(RENDER, "list_sheets")
    sheets = listed.get("sheets") if isinstance(listed, dict) else listed
    assert sheets, listed

    def every_sheet():
        for n in range(1, len(sheets) + 1):
            result = call(RENDER, "export_pdf", {"path": f"/cache/full/sheet-{n}.png",
                                                 "format": "png", "dpi": 40, "sheets": [n]})
            files = result.get("files") or []
            assert files, (n, result)
            for f in files:
                magic(to_host(f))
    check(f"{len(sheets)} sheets as PNG", every_sheet)

    def pdf():
        call(RENDER, "export_pdf", {"path": "/cache/full/all.pdf", "format": "pdf",
                                    "sheets": list(range(1, len(sheets) + 1))})
        magic(WORK / "cache" / "full" / "all.pdf")
    check("all sheets as one PDF", pdf)

    scenes = call(RENDER, "list_scenes")
    rows = scenes.get("scenes") if isinstance(scenes, dict) else scenes
    names = [r["name"] for r in rows or [] if isinstance(r, dict) and r.get("name")]

    def every_view():
        for i, name in enumerate(names):
            call(RENDER, "export_view", {"view": name, "path": f"/cache/full/view-{i}.png",
                                         "width": 320, "height": 200})
            magic(WORK / "cache" / "full" / f"view-{i}.png")
    check(f"{len(names)} saved views as PNG", every_view)

    def glb():
        reply = call(RENDER, "export_file", {"path": "/cache/full/model.glb", "layers": True},
                     ok=False)
        if not reply.get("ok"):
            assert "layers" in str(reply.get("error")), reply
            call(RENDER, "export_file", {"path": "/cache/full/model.glb"})
        magic(WORK / "cache" / "full" / "model.glb")
    check("the 3D model as GLB", glb)

    def inline():
        call(RENDER, "render_sheet", {"sheet": 1, "dpi": 30})
        if names:
            call(RENDER, "export_view", {"view": names[0], "width": 160, "height": 100})
        call(RENDER, "screenshot", {"width": 160, "height": 100, "view": "iso", "fit": True})
    check("inline images (no file written)", inline)

    print("== guard rails inside the containers")

    def not_root():
        for base in (RENDER, MCP):
            [uid] = python(base, f"import os; print({MARK!r} + str(os.getuid()))")
            assert uid != "0", f"{base}: IngeTrazo runs as root"
    check("IngeTrazo does not run as root", not_root)

    def read_only_data():
        code = ("import os\n"
                "for p in ('/data/full-probe', '/opt/ingetrazo/full-probe', '/etc/full-probe'):\n"
                "    try:\n"
                "        open(p, 'w').write('x')\n"
                f"        print({MARK!r} + 'WROTE ' + p)\n"
                "    except OSError:\n"
                f"        print({MARK!r} + 'DENIED ' + p)\n")
        got = python(RENDER, code)
        assert got and all(line.startswith("DENIED") for line in got), got
        assert not (WORK / "data" / "full-probe").exists()
    check("render engine: Python cannot write /data, the app or /etc", read_only_data)

    def busy_health():
        t = threading.Thread(target=python, args=(RENDER, "import time; time.sleep(8)"))
        t.start()
        time.sleep(2)
        with urllib.request.urlopen(RENDER + "/healthz", timeout=30) as r:
            body = json.loads(r.read())
        t.join(60)
        assert r.status == 200 and body.get("status") == "busy", body
        assert set(body) <= {"status", "busy_seconds", "build"}, body
    check("/healthz says busy during a long call", busy_health)

    print("== mcp engine")

    def tools():
        status, reply = post(MCP, "/rpc", {"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        names = {t["name"] for t in reply["result"]["tools"]}
        need = {"open_document", "save_document", "export_pdf", "export_view", "export_file",
                "import_file", "query_model", "run_python", "list_sheets", "list_scenes",
                "render_sheet", "document_info"}
        assert need <= names, need - names
    check("tools/list has what the gateway offers", tools)

    def confined():
        for name, args in (("import_file", {"path": "/etc/passwd"}),
                           ("open_document", {"path": "/data/../etc/passwd"}),
                           ("export_pdf", {"path": "/cache/x.pdf"}),
                           ("save_document", {"path": "/tmp/x.igz"})):
            assert rpc(name, args)["isError"], name
    check("paths outside /data refused", confined)

    def read_only_mount():
        result = rpc("save_document", {"path": "/data/lib/blocked.igz"})
        assert result.get("isError") or not (WORK / "data" / "lib" / "blocked.igz").exists()
        assert not (WORK / "data" / "lib" / "blocked.igz").exists()
    check("a read-only mount stays unwritten", read_only_mount)

    def round_trip():
        before = call(MCP, "list_sheets")
        n = len(before.get("sheets") if isinstance(before, dict) else before)
        call(MCP, "save_document", {"path": "/data/full-copy.igz"})
        assert (WORK / "data" / "full-copy.igz").stat().st_size > 0
        call(MCP, "open_document", {"path": "/data/full-copy.igz", "discard_changes": True})
        after = call(MCP, "list_sheets")
        assert len(after.get("sheets") if isinstance(after, dict) else after) == n
        call(MCP, "export_pdf", {"path": "/data/out/full.pdf", "format": "pdf"})
        magic(WORK / "data" / "out" / "full.pdf")
    check("save, open again, export into /data", round_trip)

    print("== full engine test passed")


if __name__ == "__main__":
    main()
