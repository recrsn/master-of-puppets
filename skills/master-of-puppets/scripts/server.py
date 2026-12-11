#!/usr/bin/env python3
"""Headless state daemon for master-of-puppets.

Usage: python3 -I server.py [port]   (default: serverPort/dashboardPort in config.json, else 4720)
Run it in the background. There is one daemon per machine: when one already
answers on the port, this prints "already serving" and exits 0.

Endpoints (localhost only):
  POST /run      {"script": "coordinator"|"puppet", "argv", "env"} from coordinator.py and
                 puppet.py, which are thin clients. Runs the command in-process (mutations
                 under one lock) and streams SSE `out`, `err` and `exit` events.
  POST /restart  {"source"} from install: restart from that skill copy once no command holds
                 the state lock.
  GET  /health   "ok 0"
"""
import http.server
import json
import os
import queue
import socket
import sys
import threading
import traceback
import urllib.request

# python3 -I keeps the script's own directory off sys.path; moplib is its sibling.
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.dont_write_bytecode = True  # no __pycache__ in the shared state dir
import coordinator as coordinator_cmds  # noqa: E402
import moplib  # noqa: E402
import puppet as puppet_cmds  # noqa: E402

DIR = os.path.expanduser(os.environ.get("MACHINE_LEASE_DIR") or "~/.local/state/machine-leases")


def configured_port():
    try:
        cfg = json.load(open(os.path.join(DIR, "config.json")))
        return int(cfg.get("serverPort", cfg.get("dashboardPort", 4720)))
    except (OSError, ValueError, TypeError):
        return 4720


PORT = int(sys.argv[1]) if __name__ == "__main__" and len(sys.argv) > 1 else configured_port()


def run_command(script, argv, env, emit, cancel):
    """Run one coordinator.py or puppet.py command in this thread. emit(kind, text) gets its stdout ("out")
    and stderr ("err"); a set cancel ends it at its next output or nap. Returns the exit code, or None when cancelled."""
    mod = {"coordinator": coordinator_cmds, "puppet": puppet_cmds}[script]
    moplib.RUN.env, moplib.RUN.cancel, moplib.RUN.out = env, cancel, emit
    try:
        try:
            code = mod.main(argv)
        except SystemExit as exc:
            if isinstance(exc.code, str):
                print(exc.code, file=sys.stderr)
            code = exc.code if isinstance(exc.code, int) else 0 if exc.code is None else 1
        else:
            if mod is coordinator_cmds:
                coordinator_cmds.flush_pending()
        return code or 0
    except moplib.ClientGone:
        return None
    except Exception:
        print(traceback.format_exc(), file=sys.stderr)
        return 1
    finally:
        if mod is coordinator_cmds:
            coordinator_cmds.flush_pending(send=False)
        for name in ("env", "cancel", "out"):
            moplib.RUN.__dict__.pop(name, None)


class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def from_client(self):
        """coordinator.py and puppet.py only: the custom header forces a CORS preflight, which this
        server never answers, and a browser always sends Origin on a cross-site post."""
        return (self.headers.get("Host") in {f"localhost:{PORT}", f"127.0.0.1:{PORT}"} and not self.headers.get("Origin")
                and self.headers.get("X-MOP-Client") == "1" and self.headers.get("Content-Type", "").startswith("application/json"))

    def send(self, body, ctype, code=200):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def run_post(self, req):
        """POST /run: run the command in its own thread and stream its output as SSE: `out` and `err`
        (JSON strings), then `exit` (the code). A broken stream cancels the run."""
        script, argv, env = req.get("script"), req.get("argv"), req.get("env") or {}
        if (script not in ("coordinator", "puppet") or not isinstance(argv, list) or not all(isinstance(a, str) for a in argv)
                or not isinstance(env, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in env.items())):
            self.send(b"bad request", "text/plain", 400)
            return
        events, cancel = queue.Queue(), threading.Event()

        def emit(kind, text):
            if cancel.is_set():
                raise moplib.ClientGone()
            events.put((kind, text))

        def work():
            events.put(("exit", run_command(script, argv, {k: v for k, v in env.items() if k in moplib.CLIENT_ENV}, emit, cancel)))

        threading.Thread(target=work, daemon=True).start()
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            while True:
                try:
                    kind, data = events.get(timeout=15)
                except queue.Empty:
                    self.wfile.write(b": keepalive\n\n")
                    self.wfile.flush()
                    continue
                self.wfile.write(f"event: {kind}\ndata: {json.dumps(data)}\n\n".encode())
                self.wfile.flush()
                if kind == "exit":
                    return
        except OSError:
            pass
        finally:
            cancel.set()

    def restart_post(self, req):
        """POST /restart {"source"}: once no command holds the state lock, replace this process with
        source/server.py. Open runs end; their clients rerun the resumable ones."""
        path = os.path.join(str(req.get("source") or ""), "server.py")
        if not os.path.isabs(path) or not os.path.exists(path):
            self.send(b"no server.py there", "text/plain", 400)
            return
        self.send(b"restarting", "text/plain")

        def restart():
            moplib.STATE_LOCK.acquire()
            sys.stdout.flush()
            os.execv(sys.executable, [sys.executable, "-I", path] + sys.argv[1:])

        threading.Timer(0.5, restart).start()

    def do_POST(self):
        path = self.path.split("?")[0]
        if path not in ("/run", "/restart"):
            self.send_response(404)
            self.end_headers()
            return
        if not self.from_client():
            self.send(b"forbidden", "text/plain", 403)
            return
        try:
            req = json.loads(self.rfile.read(min(int(self.headers.get("Content-Length") or 0), 1 << 20)))
        except ValueError:
            self.send(b"bad request", "text/plain", 400)
            return
        if not isinstance(req, dict):
            self.send(b"bad request", "text/plain", 400)
            return
        (self.run_post if path == "/run" else self.restart_post)(req)

    def do_GET(self):
        path = self.path.split("?")[0]
        if path == "/health":
            self.send(b"ok 0", "text/plain")
        else:
            self.send_response(404)
            self.end_headers()


def already_serving():
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{PORT}/health", timeout=2) as r:
            return r.read().startswith(b"ok")
    except OSError:
        return False


def main():
    os.makedirs(DIR, exist_ok=True)
    os.chdir(DIR)
    try:
        server = http.server.ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    except OSError:
        if already_serving():
            print(f"already serving: http://127.0.0.1:{PORT}/")
            return 0
        print(f"port {PORT} is in use by something else", file=sys.stderr)
        return 1
    server.daemon_threads = True
    sys.stdout, sys.stderr = moplib.RunOutput(sys.stdout, "out"), moplib.RunOutput(sys.stderr, "err")
    server.socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    threading.Thread(target=moplib.run_pr_poller, daemon=True).start()
    print(f"helper server: http://127.0.0.1:{PORT}/", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    sys.exit(main())
