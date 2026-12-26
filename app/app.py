"""Rinkhals Timelapse, created by aenima1337. MIT license."""
import functools
import json
import logging
import os
import re
import shutil
import signal
import subprocess
import threading
import time
import uuid
from collections import deque
from pathlib import Path

from flask import Flask, abort, jsonify, redirect, render_template, request, send_from_directory
from werkzeug.serving import ThreadedWSGIServer

from jobs import Store, event
from printer import NETWORK_ERRORS, Printer, fetch_camera, moonraker
from render import InstanceLock, Renderer
from settings import atomic_write, load_settings, paths, validated_settings


class Service:
    def __init__(self, state, snapshots, videos, config_file):
        self.state, self.snapshots, self.videos, self.config_file = state, snapshots, videos, config_file
        for directory in (state, snapshots, videos / "thumbs", config_file.parent):
            directory.mkdir(parents=True, exist_ok=True)
        self.lease = InstanceLock(state / "worker.lock")
        self.config = load_settings(config_file)
        self.store = Store(state / "jobs.sqlite3")
        self.stopping = threading.Event()
        self.renderer = Renderer(self.store, state, snapshots, videos, self.stopping, self.lease)
        self.printer = Printer(self.store, snapshots, lambda: self.config, self.stopping, self.renderer.wake)
        self.workers = []
        self.camera_lock = threading.Lock()
        self.camera_cache = (0, None, None)
        self.probe_lock = threading.Lock()
        self.telemetry = Telemetry()
        self.activity = Activity()

    def start(self):
        logging.getLogger("timelapse").addHandler(self.activity)
        for name, run in (("render-worker", self.renderer.run), ("printer-monitor", self.printer.run)):
            worker = threading.Thread(target=run, name=name)
            worker.start()
            self.workers.append(worker)

    def close(self):
        self.stopping.set()
        self.renderer.wake.set()
        for worker in self.workers:
            worker.join()
        logging.getLogger("timelapse").removeHandler(self.activity)
        with self.store.lock:
            self.store.db.close()
            self.lease.close()

    def save(self, changes):
        with self.store.lock:
            config = validated_settings(self.config, changes)
            atomic_write(self.config_file, json.dumps(config, indent=2).encode())
            self.config = config
        return config

    def enqueue(self, source, label, job_id=None, explicit=False):
        with self.store.lock:
            if self.stopping.is_set():
                raise ValueError("The service is shutting down. Try again after it restarts.")
            if len(self.renderer.images(source)) < 2:
                raise ValueError("At least two retained frames are required. Older videos may have no source frames.")
            result = self.store.enqueue(source, label, self.config, job_id, explicit)
        self.renderer.wake.set()
        return result

    def preview(self):
        target = (self.config["printer_ip"], self.config["camera_url"])
        with self.camera_lock:
            updated, previous, cached = self.camera_cache
            if target == previous and time.monotonic() - updated < 3:
                if isinstance(cached, str):
                    raise ValueError(cached)
                return cached
            try:
                data = fetch_camera(self.config)
            except NETWORK_ERRORS:
                self.camera_cache = (time.monotonic(), target, "Check the camera URL and the printer connection.")
                raise ValueError(self.camera_cache[2]) from None
            self.camera_cache = (time.monotonic(), target, data)
            return data

    def healthy(self):
        return (not self.stopping.is_set() and len(self.workers) == 2 and
                all(worker.is_alive() for worker in self.workers) and
                time.monotonic() - self.printer.heartbeat < 60)


class Activity(logging.Handler):
    def __init__(self):
        super().__init__()
        self.entries = deque(maxlen=15)

    def emit(self, record):
        self.entries.appendleft({"time": record.created, **json.loads(record.getMessage())})

    def recent(self):
        with self.lock:
            return list(self.entries)


class Telemetry:
    def __init__(self):
        self.lock = threading.Lock()
        self.previous = None
        self.cached = {}

    @staticmethod
    def _value(*paths):
        for path in paths:
            try:
                return Path("/sys/fs/cgroup", path).read_text().strip()
            except OSError:
                continue
        return ""

    @staticmethod
    def _number(value):
        return int(value) if value.isdecimal() and int(value) < 2**60 else None

    def sample(self):
        with self.lock:
            now = time.monotonic()
            if self.previous and now - self.previous[0] < 2:
                return self.cached
            value = self._value("cpu.stat")
            usage = next((int(line.split()[1]) for line in value.splitlines() if line.startswith("usage_usec ")), None)
            if usage is None:
                nanos = self._number(self._value("cpuacct/cpuacct.usage", "cpu,cpuacct/cpuacct.usage"))
                usage = nanos / 1000 if nanos is not None else None
            cpu = None
            if usage is not None and self.previous and self.previous[1] is not None:
                cpu = round(100 * (usage - self.previous[1]) / ((now - self.previous[0]) * 1e6), 1)
            self.previous = now, usage
            memory = self._number(self._value("memory.current", "memory/memory.usage_in_bytes"))
            limit = self._number(self._value("memory.max", "memory/memory.limit_in_bytes"))
            self.cached = {"cpu_percent": cpu, "memory": memory, "memory_limit": limit,
                           "pids": self._number(self._value("pids.current", "pids/pids.current")),
                           "limits": {key: os.environ.get(key) for key in (
                               "TIMELAPSE_MEMORY", "TIMELAPSE_MEMORY_SWAP", "TIMELAPSE_CPUS", "TIMELAPSE_PIDS")}}
            return self.cached


@functools.lru_cache(maxsize=512)
def video_metadata(path, modified, size):
    result = subprocess.run(["ffprobe", "-v", "error", "-threads", "1", "-select_streams", "v:0",
                             "-show_entries", "stream=width,height,duration:format=duration",
                             "-of", "json", str(path)], stdin=subprocess.DEVNULL,
                            capture_output=True, timeout=5, check=True)
    data = json.loads(result.stdout)
    stream = next(iter(data.get("streams", [])), {})
    duration = data.get("format", {}).get("duration") or stream.get("duration")
    return {"width": stream.get("width"), "height": stream.get("height"),
            "duration": float(duration) if duration and duration != "N/A" else None}


def create_app(service):
    app = Flask(__name__)
    app.config["MAX_CONTENT_LENGTH"] = 16 * 1024
    store = service.store
    printer = service.printer

    @app.before_request
    def same_site():
        if request.method == "POST" and request.headers.get("Sec-Fetch-Site") == "cross-site":
            abort(403)

    @app.errorhandler(ValueError)
    def bad_request(error):
        return jsonify(error=str(error)), 400

    @app.errorhandler(OSError)
    def storage_error(error):
        event("request_error", error=str(error))
        return jsonify(error="The operation could not access storage. Check disk space and volume permissions."), 503

    @app.get("/")
    def index():
        return render_template("index.html")

    @app.get("/healthz")
    def health():
        return jsonify(ok=service.healthy()), (200 if service.healthy() else 503)

    @app.get("/status")
    def status():
        capture = printer.active()
        frames = capture["frames"] if capture else 0
        capture_path = capture["id"] if capture else None
        jobs = store.all("""
            SELECT id, source, label, output, state, attempts, ready, progress, pid, error, finished
            FROM jobs ORDER BY CASE state WHEN 'processing' THEN 0 WHEN 'cancelling' THEN 0
            WHEN 'pending' THEN 1 ELSE 2 END, created DESC LIMIT 25
        """)
        totals = {row["state"]: row["total"] for row in store.all("SELECT state,count(*) AS total FROM jobs GROUP BY state")}
        gallery = store.one("SELECT max(finished) AS latest, count(*) AS total FROM jobs WHERE state='completed' AND output IS NOT NULL")
        return jsonify({**printer.status, "capture_id": capture_path, "frames": frames,
                        "is_printing": bool(capture), "mode": service.config["mode"], "interval": printer.interval,
                        "estimated_duration": frames / service.config["fps"], "capture_error": printer.capture_error,
                        "img_ts": capture["last_frame"] if capture else None, "jobs": jobs, "totals": totals,
                        "gallery": gallery, "logs": service.activity.recent(), "container": service.telemetry.sample()})

    @app.get("/api/settings")
    def settings():
        return jsonify(config=service.config, locations={"snapshots": str(service.snapshots), "videos": str(service.videos),
                       "state": str(service.state)}, limits=service.telemetry.sample()["limits"])

    @app.get("/api/storage")
    def storage():
        return jsonify({key: dict(zip(("total", "used", "free"), shutil.disk_usage(path)))
                        for key, path in (("snapshots", service.snapshots), ("videos", service.videos))})

    @app.post("/save_config")
    def save_settings():
        if request.is_json:
            return jsonify(config=service.save(payload()))
        service.save({"printer_ip": request.form["ip"], "mode": request.form["mode"]})
        return redirect("/")

    @app.post("/api/test_connection")
    def test_connection():
        options = validated_settings(service.config, payload())
        result = {}
        try:
            info = moonraker(options, "/server/info")
            result["moonraker"] = f"Connected · Klipper {info.get('klippy_state', 'status unavailable')}"
        except NETWORK_ERRORS:
            result["moonraker"] = "Connection failed. Check the printer address and port 7125."
        try:
            fetch_camera(options)
            result["camera"] = "Camera returned a JPEG snapshot."
        except NETWORK_ERRORS:
            result["camera"] = "Snapshot failed. Check the camera URL and make sure it returns a JPEG."
        return jsonify(result)

    @app.get("/api/camera")
    def camera():
        return service.preview(), 200, {"Content-Type": "image/jpeg", "Cache-Control": "no-store"}

    @app.get("/last_snap")
    def last_snap():
        path = printer.last_preview
        if not path or not path.is_file():
            path = max(service.renderer.images("legacy"), key=lambda p: p.stat().st_mtime, default=None)
        if not path:
            abort(404)
        return send_from_directory(path.parent, path.name, max_age=0)

    @app.get("/api/sources")
    def sources():
        rows = store.all("""
            SELECT id, filename, frames FROM captures WHERE state='interrupted' AND retained=1 AND frames>=2
            ORDER BY started DESC LIMIT 25
        """)
        count = len(service.renderer.images("legacy"))
        if count >= 2:
            rows.insert(0, {"id": "legacy", "filename": "Existing snapshots", "frames": count})
        return jsonify(rows)

    @app.post("/manual_render")
    def manual_render():
        source = payload().get("source", "legacy")
        if source == "legacy":
            name = "manual_job"
        else:
            capture = store.one("SELECT * FROM captures WHERE id=? AND state='interrupted'", (str(source),))
            if not capture:
                raise ValueError("Select an interrupted capture or the existing snapshots.")
            name = capture["filename"]
        job_id, created = service.enqueue(source, name)
        return jsonify(id=job_id, queued=created), 202

    @app.post("/api/jobs/<job_id>/<action>")
    def job_action(job_id, action):
        if action == "retry":
            job_id = service.renderer.retry(job_id, service.config)
        elif action == "cancel":
            service.renderer.cancel(job_id)
        else:
            abort(404)
        return jsonify(id=job_id), 202

    def video_path(filename):
        if filename.startswith(".") or "/" in filename or "\\" in filename or not filename.lower().endswith(".mp4"):
            abort(404)
        path = service.videos / filename
        if not path.is_file() or path.is_symlink():
            abort(404)
        return path

    @app.get("/api/videos")
    def videos():
        query = request.args.get("q", "").casefold()
        sort = request.args.get("sort", "newest")
        kind = request.args.get("filter", "all")
        page = max(1, request.args.get("page", 1, type=int))
        rows = []
        with store.lock:
            managed = {job["output"]: job for job in store.all("""
                SELECT jobs.output, captures.retained FROM jobs LEFT JOIN captures ON captures.id=jobs.source
                WHERE jobs.state='completed' AND jobs.output IS NOT NULL
            """)}
            for path in service.videos.glob("*.mp4"):
                if path.name.startswith(".") or query not in path.name.casefold() or path.is_symlink():
                    continue
                tracked = path.name in managed
                if (kind == "managed" and not tracked) or (kind == "imported" and tracked):
                    continue
                try:
                    stat = path.stat()
                except FileNotFoundError:
                    continue
                rows.append({"name": path.name, "created": stat.st_mtime, "size": stat.st_size,
                             "thumb": (service.renderer.thumbs / (path.name + ".jpg")).is_file(),
                             "rerender": tracked and managed[path.name]["retained"] != 0})
        order = {"name": "name", "largest": "size"}.get(sort, "created")
        rows.sort(key=lambda row: row[order], reverse=sort not in ("oldest", "name"))
        offset = (page - 1) * 12
        return jsonify(videos=rows[offset:offset + 12], total=len(rows), page=page)

    @app.get("/api/video_info/<filename>")
    def video_info(filename):
        path = video_path(filename)
        if not service.probe_lock.acquire(timeout=0.15):
            return jsonify(error="Video metadata is busy. Try again shortly."), 503
        try:
            stat = path.stat()
            return jsonify(video_metadata(path, stat.st_mtime_ns, stat.st_size))
        except (ValueError, OSError, subprocess.SubprocessError):
            return jsonify(error="Video metadata is unavailable for this file."), 422
        finally:
            service.probe_lock.release()

    @app.get("/thumb/<filename>")
    def thumb(filename):
        video_path(filename.removesuffix(".jpg"))
        return send_from_directory(service.renderer.thumbs, filename)

    @app.get("/video_file/<filename>")
    def video_file(filename):
        video_path(filename)
        return send_from_directory(service.videos, filename, as_attachment=request.args.get("download") == "1")

    @app.post("/api/videos/<filename>/<action>")
    def video_action(filename, action):
        with store.transaction() as db:
            path = video_path(filename)
            old_thumb = service.renderer.thumbs / (filename + ".jpg")
            if action == "rerender":
                job = store.one("SELECT * FROM jobs WHERE output=? AND state='completed'", (filename,))
                if not job:
                    raise ValueError("This video has no linked source frames.")
                token = payload().get("key", "")
                if not isinstance(token, str) or not re.fullmatch(r"[a-f0-9]{32}", token):
                    raise ValueError("Submit a fresh render request from the gallery.")
                job_id = uuid.uuid5(uuid.NAMESPACE_URL, f"{job['source']}/{token}").hex
                job_id, created = service.enqueue(job["source"], job["label"], job_id, explicit=True)
                return jsonify(id=job_id, queued=created), 202
            if action == "delete":
                path.unlink()
                db.execute("UPDATE jobs SET output=NULL WHERE output=?", (filename,))
                try:
                    old_thumb.unlink(missing_ok=True)
                except OSError as error:
                    event("thumbnail_cleanup_error", filename=filename, error=str(error))
                return jsonify(ok=True)
            if action == "rename":
                name = str(payload().get("name", "")).strip().removesuffix(".mp4")
                if not name or len(name.encode()) > 180 or name.startswith(".") or re.search(r'[<>:"/\\|?*\x00-\x1f]', name):
                    raise ValueError("Choose a name without slashes or special filename characters.")
                target = name + ".mp4"
                dest = service.videos / target
                if target == filename:
                    return jsonify(name=target)
                if dest.exists() or dest.is_symlink() or store.one("SELECT id FROM jobs WHERE output=?", (target,)):
                    raise ValueError("That video name already exists.")
                path.rename(dest)
                if old_thumb.is_file():
                    try:
                        old_thumb.rename(service.renderer.thumbs / (target + ".jpg"))
                    except OSError as error:
                        event("thumbnail_rename_error", filename=filename, error=str(error))
                db.execute("UPDATE jobs SET output=? WHERE output=?", (target, filename))
                return jsonify(name=target)
        abort(404)

    return app


def payload():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        raise ValueError("Send a JSON settings or action object.")
    return data


class Server(ThreadedWSGIServer):
    daemon_threads = False
    slots = threading.BoundedSemaphore(16)

    def get_request(self):
        connection, address = super().get_request()
        connection.settimeout(15)
        return connection, address

    def process_request(self, connection, address):
        if not self.slots.acquire(blocking=False):
            self.shutdown_request(connection)
            return
        try:
            super().process_request(connection, address)
        except BaseException:
            self.slots.release()
            raise

    def process_request_thread(self, connection, address):
        try:
            super().process_request_thread(connection, address)
        finally:
            self.slots.release()


def main():
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    logging.getLogger("werkzeug").setLevel(logging.WARNING)
    service = Service(*paths())

    def stop(signum, _frame):
        service.stopping.set()
        service.renderer.wake.set()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    try:
        with Server("0.0.0.0", 5005, create_app(service)) as server:
            server.timeout = 0.5
            service.start()
            event("service_started", port=5005)
            while not service.stopping.is_set():
                server.handle_request()
                if any(not worker.is_alive() for worker in service.workers) and not service.stopping.is_set():
                    service.stopping.set()
                    raise RuntimeError("A background worker stopped unexpectedly.")
            service.stopping.set()
    finally:
        service.close()
        event("service_stopped")


if __name__ == "__main__":
    main()
