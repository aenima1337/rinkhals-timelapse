import json
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

from jobs import event


class InstanceLock:
    def __init__(self, path):
        self.file = path.open("a+b")
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(self.file.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self.file.close()
            raise RuntimeError("The state directory is already in use by another worker.") from None

    def close(self):
        self.file.close()


class RenderError(Exception):
    pass


class Renderer:
    def __init__(self, store, state, snapshots, videos, stopping, lease, executable="ffmpeg"):
        self.store = store
        self.state = state
        self.snapshots = snapshots
        self.videos = videos
        self.thumbs = videos / "thumbs"
        self.stopping = stopping
        self.lease = lease
        self.executable = executable
        self.wake = threading.Event()

    def images(self, source):
        directory = self.snapshots if source == "legacy" else self.snapshots / source
        return sorted(path for path in directory.glob("*.jpg") if path.is_file() and not path.is_symlink())

    def _artifacts(self, job):
        stem = f".render-{job['id']}"
        return (self.videos / f"{stem}.mp4", self.state / f"{stem}.ffconcat",
                self.state / f"{stem}.progress", self.state / f"{stem}.stderr",
                self.thumbs / f"{stem}.jpg")

    def recover(self):
        for job in self.store.all("SELECT * FROM jobs WHERE state IN ('processing', 'cancelling')"):
            self._cleanup(job)
            if (self.videos / job["output"]).is_file():
                self._complete(job)
            elif job["state"] == "cancelling":
                self._cancelled(job)
            else:
                self._failure(job, "Previous render was interrupted by a restart.")

    def cancel(self, job_id):
        with self.store.transaction() as db:
            row = db.execute("SELECT state FROM jobs WHERE id=?", (job_id,)).fetchone()
            if not row:
                raise ValueError("This render job no longer exists.")
            if row["state"] == "pending":
                self._cancelled({"id": job_id})
            elif row["state"] == "processing":
                db.execute("UPDATE jobs SET state='cancelling' WHERE id=?", (job_id,))
                event("render_cancel_requested", job_id=job_id)
            elif row["state"] not in ("cancelling", "cancelled"):
                raise ValueError("This render has already finished.")
        self.wake.set()

    def retry(self, job_id, options):
        with self.store.transaction() as db:
            job = self.store.one("SELECT * FROM jobs WHERE id=?", (job_id,))
            if not job:
                raise ValueError("This render job no longer exists.")
            if job["state"] in ("pending", "processing"):
                return job_id
            if job["state"] not in ("failed", "cancelled"):
                raise ValueError("Only failed or cancelled renders can be retried.")
            active = self.store.one("""
                SELECT id FROM jobs WHERE source=? AND state IN ('pending', 'processing', 'cancelling')
            """, (job["source"],))
            if active:
                return active["id"]
            if len(self.images(job["source"])) < 2:
                raise ValueError("Two or more captured frames are required to retry this render.")
            render_options = {key: options[key] for key in json.loads(job["options"])}
            db.execute("""
                UPDATE jobs SET state='pending', attempts=0, progress=0, error=NULL, finished=NULL,
                ready=?, options=? WHERE id=?
            """, (time.time(), json.dumps(render_options), job_id))
            event("render_retry_requested", job_id=job_id)
        self.wake.set()
        return job_id

    def run(self):
        self.recover()
        while not self.stopping.is_set():
            job = self.store.claim()
            if job:
                self.render(job)
            else:
                self.wake.wait(1)
                self.wake.clear()

    def _launch(self, command, errors):
        kwargs = {}
        if os.name == "posix":
            kwargs["start_new_session"] = True
        if sys.platform.startswith("linux"):
            command = [sys.executable, str(Path(__file__).with_name("ffmpeg_child.py")),
                       str(os.getpid()), *command]
            kwargs["pass_fds"] = (self.lease.file.fileno(),)
        return subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                stderr=errors, **kwargs)

    @staticmethod
    def _terminate(process):
        if process.poll() is not None:
            return
        for sig, timeout in ((signal.SIGTERM, 3), (getattr(signal, "SIGKILL", signal.SIGTERM), None)):
            try:
                if os.name == "posix":
                    os.killpg(process.pid, sig)
                elif timeout is None:
                    process.kill()
                else:
                    process.terminate()
                process.wait(timeout=timeout)
                return
            except subprocess.TimeoutExpired:
                continue
            except ProcessLookupError:
                process.wait()
                return

    def _command(self, options, manifest, progress, output):
        height = int(options["resolution"])
        width = {480: 854, 720: 1280, 1080: 1920}[height]
        threads = str(options["threads"])
        filters = (f"scale=w='min(iw,{width})':h='min(ih,{height})':"
                   "force_original_aspect_ratio=decrease:force_divisible_by=2,setsar=1")
        return [self.executable, "-hide_banner", "-nostdin", "-loglevel", "error", "-xerror", "-y",
                "-filter_threads", threads, "-filter_complex_threads", threads,
                "-progress", str(progress), "-stats_period", "1",
                "-threads", threads, "-f", "concat", "-safe", "0", "-i", str(manifest),
                "-vf", filters, "-an", "-r", str(options["fps"]), "-c:v", "libx264",
                "-threads", threads, "-x264-params", "lookahead-threads=1",
                "-preset", "veryfast", "-pix_fmt", "yuv420p",
                "-crf", str(options["quality"]), "-movflags", "+faststart", str(output)]

    def _watch(self, job, process, progress, timeout, frames):
        deadline = time.monotonic() + timeout
        offset = 0
        value = 0
        while process.poll() is None:
            if self.stopping.is_set():
                raise RenderError("Render interrupted by service shutdown.")
            if self.store.one("SELECT state FROM jobs WHERE id=?", (job["id"],))["state"] == "cancelling":
                raise RenderError("Render cancelled.")
            if time.monotonic() >= deadline:
                raise RenderError(f"FFmpeg exceeded the {timeout}s timeout. Increase the timeout or lower the resolution.")
            if progress.exists():
                with progress.open("rb") as file:
                    file.seek(offset)
                    block = file.read(65536)
                end = block.rfind(b"\n")
                if end >= 0:
                    offset += end + 1
                    for line in block[:end].splitlines():
                        key, _, frame = line.partition(b"=")
                        if key == b"frame" and frame.strip().isdigit():
                            percent = min(99, int(frame) * 100 // frames)
                            if percent > value:
                                value = percent
                                self.store.update(job["id"], progress=value)
            self.stopping.wait(0.25)

    def render(self, job):
        output, manifest, progress, errors, thumb = self._artifacts(job)
        options = json.loads(job["options"])
        process = None
        try:
            images = self.images(job["source"])
            if len(images) < 2:
                self._failure(job, "At least two captured frames are required.", retry=False)
                return
            if self.stopping.is_set():
                raise RenderError("Render interrupted by service shutdown.")
            if shutil.disk_usage(self.videos).free < 128 * 1024**2:
                raise RenderError("Video storage is low. Free at least 128 MiB before retrying.")
            self._cleanup(job)
            with manifest.open("w", encoding="utf-8", newline="\n") as file:
                file.write("ffconcat version 1.0\n")
                for image in images:
                    filename = image.as_posix()
                    if "\n" in filename or "\r" in filename:
                        raise RenderError("A frame filename contains a line break. Rename that frame before retrying.")
                    escaped = filename.replace("'", "'\\''")
                    file.write(f"file '{escaped}'\noption framerate {options['fps']}\n"
                               f"duration {1 / options['fps']:.9f}\n")
            with errors.open("wb") as error_file:
                process = self._launch(self._command(options, manifest, progress, output), error_file)
                self.store.update(job["id"], pid=process.pid)
                event("render_started", job_id=job["id"], source=job["source"], pid=process.pid,
                      attempts=job["attempts"], frames=len(images))
                self._watch(job, process, progress, options["timeout"], len(images))
            if process.returncode or not output.is_file() or not output.stat().st_size:
                with errors.open("rb") as file:
                    file.seek(max(0, errors.stat().st_size - 1200))
                    detail = file.read().decode("utf-8", errors="replace").strip()
                raise RenderError(f"FFmpeg exited with code {process.returncode}. {detail}".strip())
            shutil.copyfile(images[-1], thumb)
            with self.store.lock:
                if self.store.one("SELECT state FROM jobs WHERE id=?", (job["id"],))["state"] == "cancelling":
                    self._cancelled(job)
                    return
                thumb.replace(self.thumbs / (job["output"] + ".jpg"))
                output.replace(self.videos / job["output"])
                self._complete(job)
        except (OSError, RenderError) as error:
            if process:
                self._terminate(process)
            self._failure(job, str(error), pid=process.pid if process else None)
        finally:
            if process:
                self._terminate(process)
            self._cleanup(job)

    def _cleanup(self, job):
        for path in self._artifacts(job):
            try:
                path.unlink(missing_ok=True)
            except OSError as error:
                event("render_cleanup_error", job_id=job["id"], file=path.name, error=str(error))

    def _complete(self, job):
        self.store.update(job["id"], state="completed", progress=100, pid=None, error=None, finished=time.time())
        event("render_completed", job_id=job["id"], output=job["output"])

    def _cancelled(self, job):
        self.store.update(job["id"], state="cancelled", pid=None, error=None, finished=time.time())
        event("render_cancelled", job_id=job["id"])

    def _failure(self, job, error, retry=True, pid=None):
        with self.store.lock:
            if self.store.one("SELECT state FROM jobs WHERE id=?", (job["id"],))["state"] == "cancelling":
                self._cancelled(job)
                return
            will_retry = retry and job["attempts"] <= json.loads(job["options"])["retries"]
            delay = 15 * 2 ** (job["attempts"] - 1) if will_retry else 0
            now = time.time()
            self.store.update(job["id"], state="pending" if will_retry else "failed",
                              pid=None, error=error, ready=now + delay, finished=None if will_retry else now)
        event("render_error", job_id=job["id"], pid=pid, attempts=job["attempts"], retry_in=delay, error=error)
