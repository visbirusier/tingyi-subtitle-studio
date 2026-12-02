"""Local review window. The desktop app owns the server and its export process."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from functools import lru_cache, partial
import io
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
from threading import BoundedSemaphore, Lock, Thread
import wave

from project import Busy, Project, exclusive
from media import MediaError
from preview import poster
from timing import RATE


def serve(folder, source, info):
    if not (folder / "project.sqlite3").is_file():
        raise ValueError("这部影片还没有字幕工程。请先生成中文字幕。")
    with Project(folder) as project:
        if not project.meta("lines_ready"):
            raise ValueError("对白时间轴尚未完成。请在主窗口继续处理。")
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    server.folder, server.source = folder, source
    server.poster = lru_cache(maxsize=8)(partial(poster, source, info))
    server.frame_slots = BoundedSemaphore(2)
    server.show_sounds = "--no-sound-labels" not in sys.argv
    server.origin = f"http://127.0.0.1:{server.server_port}"
    server.prefix = "/" + secrets.token_urlsafe(32) + "/"
    server.state = {"running": False}
    server.guard = Lock()
    server.exporter = None
    print(json.dumps({"editor_url": server.origin + server.prefix}), flush=True)
    try:
        server.serve_forever()
    finally:
        server.server_close()
        if server.exporter and server.exporter.poll() is None:
            server.exporter.terminate()


def run_export(server):
    print(json.dumps({"review_busy": True}), flush=True)
    final = {"error": "导出中断。重新导出可继续。"}
    try:
        command = [sys.executable, "-B", *[a for a in sys.argv if a != "--editor"],
                   "--from-project", server.folder.name]
        with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)) as child:
            server.exporter = child
            for line in child.stdout:
                try:
                    data = json.loads(line.decode("utf-8"))
                except (ValueError, UnicodeError):
                    continue
                if "stage" in data:
                    with server.guard:
                        server.state.update(stage=data["stage"], fraction=data["fraction"])
                if "error" in data or "output" in data:
                    final = data
            child.wait()
    except OSError as exc:
        final = {"error": str(exc)}
    finally:
        with server.guard:
            server.state = dict(final, running=False)
            server.exporter = None
        print(json.dumps({"review_busy": False}), flush=True)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def respond(self, status, content, mime="application/json"):
        if mime == "application/json":
            content = json.dumps(content, ensure_ascii=False).encode()
        self.send_response(status)
        for key, value in (("Content-Type", mime), ("Content-Length", str(len(content))),
                           ("Cache-Control", "no-store"), ("Referrer-Policy", "no-referrer"),
                           ("X-Content-Type-Options", "nosniff"), ("X-Frame-Options", "DENY"),
                           ("Content-Security-Policy", "default-src 'self'; script-src 'self'; "
                            "style-src 'unsafe-inline'; img-src 'self'; media-src 'self' blob:; "
                            "frame-ancestors 'none'; base-uri 'none'")):
            self.send_header(key, value)
        self.end_headers()
        try:
            self.wfile.write(content)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass

    def request_route(self, mutate):
        server = self.server
        if not mutate and self.path == "/favicon.ico" and self.headers.get("Host") == server.origin.removeprefix("http://"):
            return self.respond(204, b"", "image/x-icon")
        if self.headers.get("Host") != server.origin.removeprefix("http://") or not self.path.startswith(server.prefix):
            return self.respond(404, {"error": "地址无效。"})
        route = self.path[len(server.prefix):]
        try:
            if mutate:
                if self.headers.get("Origin") != server.origin or self.headers.get_content_type() != "application/json":
                    return self.respond(403, {"error": "请从本机校对页操作。"})
                size = int(self.headers.get("Content-Length", 0))
                if not 0 < size <= 32000:
                    raise ValueError("请求大小无效。")
                body = json.loads(self.rfile.read(size))
                if not isinstance(body, dict):
                    raise ValueError("请求格式无效。")
                return self.change(route, body)
            if route == "":
                return self.respond(200, Path(__file__).with_name("review.html").read_bytes(), "text/html; charset=utf-8")
            if route == "review.js":
                return self.respond(200, Path(__file__).with_name("review.js").read_bytes(), "text/javascript; charset=utf-8")
            if route == "status":
                with server.guard:
                    return self.respond(200, server.state)
            with Project(server.folder) as project:
                if route == "lines":
                    cached = project.meta("sounds") if server.show_sounds else None
                    hidden = set(cached[0]) if cached else set()
                    lines = [r for r in project.rows() if r["id"] not in hidden]
                    return self.respond(200, {"title": server.source.name, "lines": lines, "terms": project.glossary()})
                if route.startswith(("audio/", "frame/")) and route[6:].isdecimal():
                    row = project.db.execute("SELECT start,end FROM lines WHERE id=?", (int(route[6:]),)).fetchone()
                    if row:
                        if route.startswith("frame/"):
                            with server.frame_slots:
                                frame = server.poster((row[0] + row[1]) / 2)
                            return self.respond(200, frame, "image/jpeg")
                        # Include a short lead-in and release, always from this project's original clock.
                        start = max(0, round((row[0] - .25) * RATE))
                        end = min(round((row[1] + .25) * RATE), start + 40 * RATE)
                        with project.pcm.open("rb") as pcm:
                            pcm.seek(2 * start)
                            audio = pcm.read(2 * (end - start))
                        buf = io.BytesIO()
                        with wave.open(buf, "wb") as wav:
                            wav.setparams((1, 2, RATE, 0, "NONE", "not compressed"))
                            wav.writeframes(audio)
                        return self.respond(200, buf.getvalue(), "audio/wav")
            return self.respond(404, {"error": "没有这一项。"})
        except Busy as exc:
            self.respond(409, {"error": str(exc)})
        except (KeyError, ValueError, OSError, MediaError) as exc:
            self.respond(400, {"error": str(exc)})

    def change(self, route, body):
        server = self.server
        if route == "export":
            with server.guard:
                if not server.state["running"]:
                    server.state = {"running": True, "stage": "准备导出", "fraction": 0}
                    Thread(target=run_export, args=(server,), daemon=True).start()
            return self.respond(202, {"ok": True})
        with server.guard:
            if server.state["running"]:
                raise Busy("导出进行中，请在完成后保存。")
        with exclusive(server.folder), Project(server.folder) as project:
            if route == "save":
                project.edit(int(body["id"]), int(body["revision"]), body["source"], body["chinese"],
                             body.get("confirmed") is True)
            elif route == "term":
                project.set_term(body["source"], body["target"])
            elif route == "folder":
                last = project.meta("export")
                if not last or not Path(last["output"]).is_file():
                    raise ValueError("找不到已导出的成片。")
                path = str(Path(last["output"]).parent)
                if os.name == "nt":
                    os.startfile(path)
                else:
                    subprocess.Popen(["open", path])
            else:
                return self.respond(404, {"error": "没有这一项。"})
        self.respond(200, {"ok": True})

    def do_GET(self):
        self.request_route(False)

    def do_POST(self):
        self.request_route(True)
