"""回放服务：把 episodes/*.json 复制进 viz/，生成 index.json，起本地服务。
用法：python viz/serve.py  然后浏览器开 http://127.0.0.1:8777/replay.html
"""
from __future__ import annotations

import http.server
import json
import os
import shutil
import socketserver
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
EP = ROOT / "episodes"
VIZ = ROOT / "viz"
PORT = 8777


def sync():
    names = []
    for p in sorted(EP.glob("ep_*.json")):
        shutil.copy2(p, VIZ / p.name)
        names.append(p.name)
    (VIZ / "index.json").write_text(json.dumps(names, ensure_ascii=False), encoding="utf-8")
    print(f"同步 {len(names)} 局到 viz/，index.json 已更新")
    return names


class Handler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *a):
        pass


def make_server(host: str = "127.0.0.1", port: int | None = None, directory: str | Path | None = None):
    """Create the local HTTP server; port=0 binds an ephemeral port for tests."""
    handler = Handler
    if directory is not None:
        directory = str(directory)

        class _DirectoryHandler(Handler):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, directory=directory, **kwargs)

        handler = _DirectoryHandler
    return socketserver.TCPServer((host, PORT if port is None else port), handler)


def main(host: str = "127.0.0.1", port: int | None = None,
         directory: str | Path | None = None, block: bool = True) -> int:
    sync()
    target_dir = VIZ if directory is None else Path(directory)
    os.chdir(target_dir)
    with make_server(host, port, directory=target_dir) as httpd:
        addr, bound_port = httpd.server_address[:2]
        print(f"服务已起: http://{addr}:{bound_port}/replay.html")
        print("Ctrl+C 停止")
        if block:
            try:
                httpd.serve_forever()
            except KeyboardInterrupt:
                pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
