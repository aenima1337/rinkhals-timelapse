import math
import shutil
import time
import uuid

import requests

from jobs import event
from settings import atomic_write, camera_url, printer_host


TERMINAL = {"complete", "standby", "error", "cancelled"}
ACTIVE = {"printing", "paused"}
NETWORK_ERRORS = (requests.RequestException, ValueError, KeyError, TypeError, OverflowError)


def valid_history(items):
    return [item for item in items if isinstance(item, dict) and item.get("job_id")
            and isinstance(item.get("start_time"), (int, float)) and math.isfinite(item["start_time"])]


def moonraker(config, endpoint, params=None):
    base = f"http://{printer_host(config['printer_ip'])}:7125"
    with requests.get(base + endpoint, params=params, timeout=(2, 3)) as response:
        response.raise_for_status()
        return response.json()["result"]


def fetch_camera(config):
    deadline = time.monotonic() + 6
    content = bytearray()
    with requests.get(camera_url(config), timeout=(2, 3), stream=True) as response:
        response.raise_for_status()
        for chunk in response.iter_content(16384):
            content.extend(chunk)
            if len(content) > 8 * 1024**2 or time.monotonic() > deadline:
                raise ValueError("Camera response is too large or too slow. Use a JPEG snapshot URL.")
    if not content.startswith(b"\xff\xd8") or not content.rstrip().endswith(b"\xff\xd9"):
        raise ValueError("The camera URL must return a complete JPEG snapshot.")
    return bytes(content)


class Printer:
    def __init__(self, store, snapshots, settings, stopping, wake):
        self.store = store
        self.snapshots = snapshots
        self.settings = settings
        self.stopping = stopping
        self.wake = wake
        self.status = {"connected": False, "state": "unknown", "filename": "", "progress": 0}
        self.history = []
        self.history_key = None
        self.history_at = 0
        self.interval_key = None
        self.interval_setting = None
        self.interval = 0
        self.last_preview = None
        self.capture_error = None
        self.prune_at = 0
        self.heartbeat = time.monotonic()

    def active(self):
        return self.store.one("SELECT * FROM captures WHERE state='active'")

    def poll(self):
        config = self.settings()
        try:
            result = moonraker(config, "/printer/objects/query", {"virtual_sdcard": "", "print_stats": ""})
            stats = result["status"]["print_stats"]
            state = stats["state"]
            filename = stats["filename"]
            sd = result["status"]["virtual_sdcard"]
            if not isinstance(state, str) or not isinstance(filename, str):
                raise ValueError("Invalid Moonraker print status")
            sd["progress"] = float(sd.get("progress", 0))
            progress = max(0, min(100, int(sd["progress"] * 100)))
        except NETWORK_ERRORS as error:
            if self.status["connected"]:
                event("moonraker_disconnected", printer=config["printer_ip"], error=str(error))
            self.status = {**self.status, "connected": False,
                           "error": "Moonraker is unavailable. Check the printer, network, and port 7125."}
            self.history_key = None
            return
        capture = self.active()
        key = (config["printer_ip"], state, filename, self._changed(capture, config, stats, sd, result))
        now = time.monotonic()
        if self.history_key != key or (state in ACTIVE and now - self.history_at >= 20):
            try:
                self.history = valid_history(moonraker(config, "/server/history/list", {"limit": 10, "order": "desc"})["jobs"])
            except NETWORK_ERRORS:
                self.history = []
            if capture and capture["identity"] and key[-1] and config["printer_ip"] == capture["printer"]:
                identity = capture["identity"]
                if not any(self.history_identity(capture["printer"], item) == identity for item in self.history):
                    try:
                        previous = moonraker(config, "/server/history/job", {"uid": identity.split("/")[1]})["job"]
                        self.history.extend(valid_history([previous]))
                    except NETWORK_ERRORS:
                        pass
            self.history_key, self.history_at = key, now
        if config["printer_ip"] != self.settings()["printer_ip"]:
            return
        if not self.status["connected"]:
            event("moonraker_connected", printer=config["printer_ip"])
        self.status = {"connected": True, "state": state, "filename": filename, "progress": progress}
        capture = self.observe(config, stats, sd, result.get("eventtime"), self.history)
        if capture and capture["state"] == "active" and state == "printing":
            self.capture(capture, config, stats, sd)
        if not capture or capture["id"] != self.interval_key:
            self.interval = 0

    @staticmethod
    def _changed(capture, config, stats, sd, result):
        if not capture:
            return False
        return (capture["printer"] != config["printer_ip"] or
                capture["filename"] != stats["filename"] or
                Printer._regressed(capture["eventtime"], result.get("eventtime"), 1) or
                (stats["state"] in ACTIVE and (
                    Printer._regressed(capture["duration"], stats.get("total_duration"), 3) or
                    (capture["duration"] is None and
                     Printer._regressed(capture["position"], sd.get("file_position"), 0)))))

    @staticmethod
    def _regressed(previous, current, tolerance):
        return previous is not None and current is not None and current + tolerance < previous

    @staticmethod
    def history_identity(host, job):
        return f"{host}/{job['job_id']}/{job.get('start_time')}"

    def observe(self, config, stats, sd, eventtime=None, history=()):
        host, filename, state = config["printer_ip"], stats["filename"], stats["state"]
        now = time.time()
        duration, position = stats.get("total_duration"), sd.get("file_position")
        started = now - (duration or 0)
        current = self.active()
        valid = valid_history(history)
        # History and printer status are separate requests. Ignore records clearly from a later print.
        running = next((item for item in valid if item.get("filename") == filename
                        and item.get("status") == "in_progress"
                        and (duration is None or abs(item["start_time"] - started) < 30)), None)
        identity = self.history_identity(host, running) if running else None
        changed = self._changed(current, config, stats, sd, {"eventtime": eventtime})
        if current:
            same_printer = current["printer"] == host
            record = next((item for item in valid if same_printer
                           and self.history_identity(host, item) == current["identity"]), None)
            if not record and same_printer and not current["identity"]:
                record = next((item for item in valid if item.get("filename") == current["filename"]
                               and item.get("status") == "completed"
                               and abs(item["start_time"] - current["started"]) < 5
                               and isinstance(item.get("end_time"), (int, float))
                               and item["end_time"] >= current["started"]), None)
            displaced = changed or (identity and current["identity"] and identity != current["identity"])
            completed_in_history = record and record.get("status") == "completed"
            if ((completed_in_history and (displaced or state not in ACTIVE)) or
                    (state == "complete" and not displaced)):
                self.store.finish_capture(current, "completed", config,
                                          record.get("total_duration") if displaced and record else duration,
                                          None if displaced else position)
                self.wake.set()
                current = None
            elif displaced or state in TERMINAL:
                self.store.finish_capture(current, "interrupted", config)
                current = None
        if state not in ACTIVE or not filename:
            return None
        if not current:
            with self.store.transaction() as db:
                known = db.execute("SELECT id FROM captures WHERE identity=?", (identity,)).fetchone()
                if known:
                    return None
                if not identity and sd.get("progress", 0) >= .99:
                    previous = db.execute("""
                        SELECT duration, position FROM captures WHERE printer=? AND filename=? AND state='completed'
                        ORDER BY started DESC LIMIT 1
                    """, (host, filename)).fetchone()
                    if previous and (
                        (duration is not None and previous["duration"] is not None and
                         abs(duration - previous["duration"]) <= 3) or
                        (duration is None and position is not None and position == previous["position"])
                    ):
                        return None
                capture_id = uuid.uuid4().hex
                db.execute("""
                    INSERT INTO captures(id, printer, filename, identity, state, started, duration, position, eventtime)
                    VALUES (?, ?, ?, ?, 'active', ?, ?, ?, ?)
                """, (capture_id, host, filename, identity, started, duration, position, eventtime))
            event("capture_started", capture_id=capture_id, printer=host, filename=filename, identity=identity)
        else:
            with self.store.transaction() as db:
                if identity and not current["identity"]:
                    known = db.execute("SELECT id FROM captures WHERE identity=?", (identity,)).fetchone()
                    if not known:
                        db.execute("UPDATE captures SET identity=? WHERE id=?", (identity, current["id"]))
                db.execute("UPDATE captures SET duration=?, position=?, eventtime=? WHERE id=?",
                           (duration, position, eventtime, current["id"]))
        return self.active()

    def capture(self, capture, config, stats, sd):
        layer = (stats.get("info") or {}).get("current_layer") or sd.get("current_layer", 0)
        if config["mode"] == "layer":
            self.interval = 0
            self.interval_key = None
            if not layer or layer == capture["last_layer"]:
                return
        else:
            setting = (config["interval"], config["fps"])
            if (capture["id"], setting) != (self.interval_key, self.interval_setting):
                self.interval_setting = setting
                self.interval_key = capture["id"]
                self.interval = config["interval"] or self.smart_interval(config, capture["filename"])
            if capture["last_frame"] and time.time() - capture["last_frame"] < self.interval:
                return
        try:
            if shutil.disk_usage(self.snapshots).free < 128 * 1024**2:
                raise ValueError("Snapshot storage is low. Free at least 128 MiB to resume capture.")
            image = fetch_camera(config)
            if self.stopping.is_set() or config["printer_ip"] != self.settings()["printer_ip"]:
                return
            directory = self.snapshots / capture["id"]
            directory.mkdir(exist_ok=True)
            path = directory / f"frame_{time.time_ns():020d}.jpg"
            atomic_write(path, image)
            now = time.time()
            with self.store.transaction() as db:
                db.execute("UPDATE captures SET frames=frames+1,last_layer=?,last_frame=? WHERE id=?",
                           (layer, now, capture["id"]))
            self.last_preview = path
            self.capture_error = None
        except (*NETWORK_ERRORS, OSError) as error:
            message = f"Capture failed. Check the camera snapshot URL and storage. {error}"
            if not self.capture_error:
                event("capture_error", capture_id=capture["id"], error=str(error))
            self.capture_error = message

    @staticmethod
    def smart_interval(config, filename):
        try:
            estimate = moonraker(config, "/server/files/metadata", {"filename": filename}).get("estimated_time", 0)
            if estimate > 0:
                return int(max(5, min(estimate / (15 * config["fps"]), 60)))
        except NETWORK_ERRORS:
            pass
        return 15

    def prune(self):
        days = self.settings()["retention_days"]
        if not days:
            return
        with self.store.transaction() as db:
            # Only completed renders qualify. A failure/cancellation on the source protects it.
            rows = db.execute("""
                SELECT c.id FROM captures c WHERE c.state <> 'active' AND c.retained=1
                AND EXISTS (SELECT 1 FROM jobs WHERE source=c.id AND state='completed')
                AND NOT EXISTS (SELECT 1 FROM jobs WHERE source=c.id AND
                    (state <> 'completed' OR finished >= ?))
                LIMIT 1
            """, (time.time() - days * 86400,)).fetchall()
            for row in rows:
                directory = self.snapshots / row["id"]
                try:
                    if directory.exists():
                        shutil.rmtree(directory)
                    db.execute("UPDATE captures SET retained=0 WHERE id=?", (row["id"],))
                    event("frames_pruned", capture_id=row["id"])
                except OSError as error:
                    event("retention_error", capture_id=row["id"], error=str(error))

    def run(self):
        current = self.active()
        if current:
            directory = self.snapshots / current["id"]
            images = sorted(directory.glob("*.jpg"))
            if images:
                self.last_preview = images[-1]
                with self.store.transaction() as db:
                    db.execute("UPDATE captures SET frames=?,last_frame=? WHERE id=?",
                               (len(images), images[-1].stat().st_mtime, current["id"]))
        while not self.stopping.is_set():
            self.heartbeat = time.monotonic()
            self.poll()
            if time.monotonic() >= self.prune_at:
                self.prune()
                self.prune_at = time.monotonic() + 1800
            self.stopping.wait(2)
