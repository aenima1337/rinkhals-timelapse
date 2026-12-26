import concurrent.futures
import json
import logging
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import requests

from app import Service, create_app
from settings import DEFAULTS


FFMPEG = shutil.which("ffmpeg")


def until(check, timeout=15):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = check()
        if value:
            return value
        time.sleep(0.025)
    raise AssertionError("Expected state was not reached before the deadline")


class ServiceTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="rinkhals test ")
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.paths = (root / "data", root / "frames", root / "videos", root / "data" / "config.json")
        self.service = Service(*self.paths)
        self.addCleanup(lambda: self.service.close())
        self.service.config = {**DEFAULTS, "timeout": 5, "retries": 1}
        self.store = self.service.store
        self.renderer = self.service.renderer
        self.printer = self.service.printer
        self.web = create_app(self.service)
        self.client = self.web.test_client()

    def frames(self, source="legacy", count=2):
        root = self.service.snapshots if source == "legacy" else self.service.snapshots / source
        root.mkdir(exist_ok=True)
        for index in range(count):
            (root / f"frame_{index:03d}.jpg").write_bytes(b"mock frame")
        return root

    def observe(self, state="printing", duration=14, filename="repeat.gcode", progress=1, **kwargs):
        return self.printer.observe(self.service.config, {"state": state, "filename": filename, "total_duration": duration},
                                    {"is_active": True, "progress": progress, "file_position": int(progress * 100)}, **kwargs)

    def job(self, job_id):
        return self.store.one("SELECT * FROM jobs WHERE id=?", (job_id,))

    def worker(self):
        worker = threading.Thread(target=self.renderer.run)
        worker.start()
        self.service.workers.append(worker)
        return worker

    def launch_script(self, code):
        return patch.object(self.renderer, "_command", return_value=[sys.executable, "-c", code])

    def test_repeated_100_percent_never_enqueues_before_completion(self):
        initial = self.observe(progress=0.1)
        for _ in range(50):
            self.assertEqual(self.observe(duration=30)["id"], initial["id"])
        self.assertIsNone(self.store.one("SELECT id FROM jobs"))

    def test_duplicate_completion_after_restart_and_same_filename_reprint(self):
        first = self.observe()
        self.frames(first["id"])
        for _ in range(10):
            self.observe("complete", duration=20)
        self.assertEqual(self.job(first["id"])["state"], "pending")
        self.service.close()
        self.service = Service(*self.paths)
        self.store, self.printer = self.service.store, self.service.printer
        self.observe("complete", duration=20)
        self.assertIsNone(self.observe("printing", duration=20))
        self.observe("complete", duration=20)
        self.assertEqual(len(self.store.all("SELECT id FROM jobs")), 1)
        second = self.observe(duration=1, progress=0)
        self.assertNotEqual(second["id"], first["id"])
        self.observe("complete", duration=10)
        self.assertEqual(len(self.store.all("SELECT id FROM jobs")), 2)

    def test_disconnect_resume_and_recover_history_completion(self):
        now = time.time()
        history = {"job_id": "0012", "filename": "repeat.gcode", "status": "in_progress", "start_time": now - 14}
        stats = {"eventtime": 110, "status": {"print_stats": {"state": "printing", "filename": "repeat.gcode",
                 "total_duration": 14}, "virtual_sdcard": {"progress": 1}}}
        with patch("printer.moonraker", side_effect=[stats, {"jobs": [history]}, requests.ConnectionError("offline"),
                                                     stats, {"jobs": [history]}]):
            self.printer.poll()
            capture = self.printer.active()
            self.printer.poll()
            self.assertFalse(self.printer.status["connected"])
            self.assertEqual(self.printer.active()["id"], capture["id"])
            self.printer.poll()
            self.assertEqual(self.printer.active()["id"], capture["id"])
        self.frames(capture["id"])
        self.observe("standby", filename="", duration=0, eventtime=2,
                     history=[{**history, "status": "completed", "end_time": now}])
        self.assertEqual(self.job(capture["id"])["state"], "pending")
        self.assertIsNone(self.printer.active())

    def test_pause_resume_and_printer_restart_keep_sources_isolated(self):
        initial = self.observe(eventtime=100, progress=.8)
        root = self.frames(initial["id"])
        self.assertEqual(self.observe("paused", eventtime=101)["id"], initial["id"])
        self.assertEqual(self.observe(duration=18, eventtime=104)["id"], initial["id"])
        other = self.observe(duration=0, eventtime=4, progress=.1)
        self.assertNotEqual(initial["id"], other["id"])
        self.assertIsNone(self.job(initial["id"]))
        self.assertEqual(len(list(root.glob("*.jpg"))), 2)
        self.assertEqual(self.store.one("SELECT state FROM captures WHERE id=?", (initial["id"],))["state"], "interrupted")

    def test_layer_and_time_capture_with_retention(self):
        image = b"\xff\xd8mock\xff\xd9"
        capture = self.observe(progress=.25)
        with patch("printer.fetch_camera", return_value=image) as camera:
            self.printer.capture(capture, self.service.config, {"info": {"current_layer": 5}}, {})
            self.printer.capture(self.printer.active(), self.service.config, {"info": {"current_layer": 5}}, {})
            self.printer.capture(self.printer.active(), self.service.config, {}, {"current_layer": 6})
            self.assertEqual(camera.call_count, 2)
            self.service.config.update(mode="time", interval=5)
            with self.store.transaction() as db:
                db.execute("UPDATE captures SET last_frame=0 WHERE id=?", (capture["id"],))
            self.printer.capture(self.printer.active(), self.service.config, {}, {})
            self.assertEqual(camera.call_count, 3)
        self.assertEqual(self.printer.active()["frames"], 3)
        self.assertEqual(self.printer.interval, 5)
        self.observe("complete", duration=20)
        self.service.config["retention_days"] = 1
        self.store.update(capture["id"], state="failed", finished=time.time() - 172800)
        self.printer.prune()
        self.assertEqual(len(self.renderer.images(capture["id"])), 3)
        self.store.update(capture["id"], state="completed")
        self.printer.prune()
        self.assertEqual(len(self.renderer.images(capture["id"])), 0)

    def test_concurrent_requests_dedupe_and_run_one_subprocess(self):
        legacy = self.frames()
        with concurrent.futures.ThreadPoolExecutor(max_workers=12) as pool:
            def enqueue(_):
                return self.web.test_client().post("/manual_render", json={}).get_json()["id"]
            ids = set(pool.map(enqueue, range(30)))
        self.assertEqual(len(ids), 1)
        capture = self.observe(progress=.25)
        self.frames(capture["id"])
        self.observe("complete", duration=20)
        processes = []
        launch = self.renderer._launch

        def tracked(*args):
            self.assertTrue(all(proc.poll() is not None for proc in processes))
            process = launch(*args)
            processes.append(process)
            return process

        self.service.config["retries"] = 0
        with self.launch_script("import time; time.sleep(.25); raise SystemExit(4)"), patch.object(self.renderer, "_launch", tracked):
            self.worker()
            until(lambda: len(processes) == 2 and all(proc.poll() is not None for proc in processes))
        until(lambda: not self.store.all("SELECT id FROM jobs WHERE state='processing'"))
        self.assertEqual(len(list(legacy.glob("*.jpg"))), 2)

    def test_ffmpeg_failure_backoff_and_retry_limit(self):
        root = self.frames()
        job_id, _ = self.service.enqueue("legacy", "failure")
        with self.launch_script("import sys; sys.stderr.write('test encoder failure'); sys.exit(7)"):
            self.renderer.render(self.store.claim())
            first = self.job(job_id)
            self.assertEqual(first["state"], "pending")
            self.assertIn("test encoder failure", first["error"])
            self.assertGreater(first["ready"] - time.time(), 10)
            self.assertIsNone(self.store.claim())
            self.store.update(job_id, ready=0)
            self.renderer.render(self.store.claim())
        self.assertEqual(self.job(job_id)["state"], "failed")
        self.assertEqual(self.job(job_id)["attempts"], 2)
        self.assertIsNone(self.store.claim())
        self.assertEqual(len(list(root.glob("*.jpg"))), 2)
        self.assertFalse(list(self.service.videos.glob("*.mp4")))

    def test_timeout_terminates_and_reaps_process(self):
        root = self.frames()
        self.service.config.update(timeout=0.3, retries=0)
        job_id, _ = self.service.enqueue("legacy", "timeout")
        captured = []
        launch = self.renderer._launch

        def tracked(*args):
            process = launch(*args)
            captured.append(process)
            return process

        with self.launch_script("import time; time.sleep(3600)"), patch.object(self.renderer, "_launch", tracked):
            self.renderer.render(self.store.claim())
        self.assertEqual(len(captured), 1)
        self.assertIsNotNone(captured[0].poll())
        row = self.job(job_id)
        self.assertIn("exceeded", row["error"])
        self.assertEqual(row["state"], "failed")
        self.assertIsNone(row["pid"])
        self.assertEqual(len(list(root.glob("*.jpg"))), 2)
        self.assertFalse(list(self.service.state.glob(".render-*")))

    def test_cancel_and_graceful_shutdown_terminate_current_renderer(self):
        root = self.frames()
        first, _ = self.service.enqueue("legacy", "cancel")
        captured = []
        launch = self.renderer._launch

        def tracked(*args):
            process = launch(*args)
            captured.append(process)
            return process

        with self.launch_script("import time; time.sleep(3600)"), patch.object(self.renderer, "_launch", tracked):
            worker = self.worker()
            until(lambda: self.job(first)["pid"])
            self.assertEqual(self.client.post(f"/api/jobs/{first}/cancel", json={}).status_code, 202)
            until(lambda: self.job(first)["state"] == "cancelled")
            self.renderer.retry(first, self.service.config)
            until(lambda: self.job(first)["pid"])
            self.service.stopping.set()
            self.renderer.wake.set()
            worker.join(8)
        self.assertFalse(worker.is_alive())
        self.assertEqual(len(captured), 2)
        self.assertTrue(all(process.poll() is not None for process in captured))
        self.assertEqual(self.job(first)["state"], "pending")
        self.assertEqual(len(list(root.glob("*.jpg"))), 2)

    def test_container_restart_discards_partial_and_nondestructively_recovers_published_output(self):
        root = self.frames()
        job_id, _ = self.service.enqueue("legacy", "restart")
        job = self.store.claim()
        self.renderer._artifacts(job)[0].write_bytes(b"incomplete")
        self.service.close()
        self.service = Service(*self.paths)
        self.store, self.renderer = self.service.store, self.service.renderer
        self.renderer.recover()
        self.assertEqual(self.job(job_id)["state"], "pending")
        self.assertFalse(self.renderer._artifacts(job)[0].exists())
        self.store.update(job_id, ready=0)
        job = self.store.claim()
        (self.service.videos / job["output"]).write_bytes(b"published")
        self.service.close()
        self.service = Service(*self.paths)
        self.store, self.renderer = self.service.store, self.service.renderer
        self.renderer.recover()
        self.assertEqual(self.job(job_id)["state"], "completed")
        self.assertIsNone(self.store.claim())
        self.assertEqual(len(list(root.glob("*.jpg"))), 2)

    @unittest.skipUnless(sys.platform.startswith("linux"), "Linux parent-death cleanup")
    def test_abrupt_owner_exit_kills_renderer_and_releases_worker_lease(self):
        state = self.service.state
        ready = state / "test-child.pid"
        script = """
import sys, time
from pathlib import Path
from render import InstanceLock, Renderer
state = Path(sys.argv[1])
lease = InstanceLock(state / "abrupt-test.lock")
renderer = Renderer(None, state, state, state, None, lease)
with (state / "test-errors.log").open("wb") as error_file:
    child = renderer._launch([sys.executable, "-c", "import time; time.sleep(3600)"], error_file)
(state / "test-child.pid").write_text(str(child.pid))
time.sleep(3600)
"""
        owner = subprocess.Popen([sys.executable, "-c", script, str(state)])
        try:
            pid = int(until(lambda: ready.read_text() if ready.exists() else None))
        finally:
            owner.kill()
            owner.wait(5)

        def child_gone():
            try:
                status = Path(f"/proc/{pid}/stat").read_text().split(") ", 1)[1]
                return status.startswith("Z ")
            except FileNotFoundError:
                return True

        until(child_gone, 5)
        from render import InstanceLock
        lease = InstanceLock(state / "abrupt-test.lock")
        lease.close()

    def test_gallery_and_settings_actions(self):
        self.assertEqual(self.client.get("/").status_code, 200)
        self.assertEqual(self.client.get("/healthz").status_code, 503)
        self.assertEqual(self.client.post("/save_config", json={"threads": 3}).status_code, 400)
        self.assertEqual(self.client.post("/save_config", data={"ip": "kobra.local", "mode": "time"}).status_code, 302)
        self.assertEqual(self.client.get("/api/settings").json["config"]["printer_ip"], "kobra.local")
        self.assertEqual(self.client.get("/manual_render").status_code, 405)
        self.frames()
        job_id, _ = self.service.enqueue("legacy", "clip")
        self.store.update(job_id, state="completed")
        output = self.job(job_id)["output"]
        (self.service.videos / output).write_bytes(b"mp4 data")
        self.assertEqual(self.client.get("/api/videos?filter=managed").json["total"], 1)
        self.assertEqual(self.client.get("/api/videos?filter=imported").json["total"], 0)
        self.assertEqual(self.client.post(f"/api/videos/{output}/rename", json={"name": "My clip"}).status_code, 200)
        name = "My clip.mp4"
        with self.client.get(f"/video_file/{name}?download=1") as download:
            self.assertIn("attachment", download.headers["Content-Disposition"])
        path = f"/api/videos/{name}/rerender"
        first = self.client.post(path, json={"key": "1" * 32}).json
        duplicate = self.client.post(path, json={"key": "2" * 32}).json
        self.assertEqual(first["id"], duplicate["id"])
        self.store.update(first["id"], state="completed")
        self.assertEqual(self.client.post(path, json={"key": "2" * 32}).json["id"], first["id"])
        self.assertEqual(self.client.post(f"/api/videos/{name}/delete", json={}).status_code, 200)
        self.assertEqual(self.client.get(f"/video_file/{name}").status_code, 404)
        self.assertEqual(len(self.renderer.images("legacy")), 2)

    @unittest.skipUnless(FFMPEG and shutil.which("ffprobe"), "FFmpeg and ffprobe are required for render smoke test")
    def test_real_render_and_video_metadata(self):
        root = self.service.snapshots
        count = 90
        subprocess.run([FFMPEG, "-v", "error", "-threads", "2", "-filter_threads", "2", "-f", "lavfi", "-i",
                        "testsrc2=size=1920x1080:rate=30", "-frames:v", str(count), "-threads", "2",
                        str(root / "frame_%04d.jpg")], check=True, timeout=90)
        (root / "frame_0001.jpg").rename(root / "frame_0001_' with spaces.jpg")
        self.service.config.update(timeout=90, retries=0)
        job_id, _ = self.service.enqueue("legacy", "1080p smoke")
        self.renderer.render(self.store.claim())
        job = self.job(job_id)
        self.assertEqual(job["state"], "completed", job["error"])
        self.assertEqual(len(self.renderer.images("legacy")), count)
        meta = self.client.get(f"/api/video_info/{job['output']}").json
        self.assertEqual((meta["width"], meta["height"]), (1920, 1080))
        self.assertAlmostEqual(meta["duration"], count / 30, delta=.04)
        with self.client.get(f"/thumb/{job['output']}.jpg") as thumb:
            self.assertEqual(thumb.status_code, 200)
        limits = {name: Path("/sys/fs/cgroup", name).read_text().strip() for name in
                  ("memory.max", "memory.peak", "memory.swap.max", "cpu.max", "pids.max", "pids.peak",
                   "memory/memory.limit_in_bytes", "memory/memory.max_usage_in_bytes",
                   "memory/memory.memsw.limit_in_bytes", "cpu/cpu.cfs_quota_us", "cpu/cpu.cfs_period_us",
                   "cpu,cpuacct/cpu.cfs_quota_us", "cpu,cpuacct/cpu.cfs_period_us", "pids/pids.max")
                  if Path("/sys/fs/cgroup", name).is_file()}
        print(f"1080p render smoke test, cgroup metrics: {json.dumps(limits)}", flush=True)
        if os.environ.get("VERIFY_RENDER_LIMITS") == "1":
            if "memory.max" in limits:
                self.assertEqual(limits["memory.max"], str(1024**3))
                self.assertEqual(limits["memory.swap.max"], str(512 * 1024**2))
                self.assertEqual(limits["cpu.max"], "150000 100000")
                self.assertEqual(limits["pids.max"], "128")
            else:
                self.assertEqual(limits["memory/memory.limit_in_bytes"], str(1024**3))
                self.assertEqual(limits["memory/memory.memsw.limit_in_bytes"], str(1536 * 1024**2))
                cpu = "cpu" if "cpu/cpu.cfs_quota_us" in limits else "cpu,cpuacct"
                self.assertEqual(int(limits[f"{cpu}/cpu.cfs_quota_us"]) / int(limits[f"{cpu}/cpu.cfs_period_us"]), 1.5)
                self.assertEqual(limits["pids/pids.max"], "128")
            peak = limits.get("memory.peak") or limits.get("memory/memory.max_usage_in_bytes")
            if peak:
                self.assertLess(int(peak), 1024**3)
            if "pids.peak" in limits:
                self.assertLess(int(limits["pids.peak"]), 128)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    unittest.main()
