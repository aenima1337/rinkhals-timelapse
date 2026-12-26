# Rinkhals Timelapse

Rinkhals Timelapse captures Anycubic prints through [Rinkhals](https://github.com/jbatonnet/Rinkhals) and Moonraker, then renders H.264 timelapses on the Docker host. It supports the Kobra S1 on a local network and requires no slicer or G-code changes for time-based capture. Layer capture uses layer values exposed by the printer. If the slicer or printer does not supply them, select time-based capture.

## Install on Raspberry Pi 5 or AMD64 Linux

Use Docker Engine with Compose v2 and a 64-bit OS. From the directory containing this checkout:

```bash
docker compose config --quiet
docker compose build --pull rinkhals-timelapse
docker compose up -d --wait --no-build rinkhals-timelapse
docker compose logs --tail=80 rinkhals-timelapse
```

Open `http://<docker-host>:5005`, enter the printer IP in Settings, and run **Test connection** before saving. Moonraker uses port `7125`. The default camera URL is `http://<printer>/webcam/?action=snapshot`. Override it with an HTTP(S) URL returning a JPEG if your camera uses a different path. Keep the web port on a trusted network. Set `TIMELAPSE_BIND=127.0.0.1` if you access the app through a local reverse proxy.

## Migrate an existing container

1. Put the updated checkout alongside the existing deployment and run the commands below from the existing deployment directory. Adapt the snapshot and video paths if the old container has custom mounts. `docker inspect` lists the actual paths. Stop between prints if possible. Frames collected by the old service remain available as **Existing snapshots** under **Render saved frames**.
2. Save the existing Compose file and back up the mounted folders and the old container’s configuration. Run this block in Bash on the Docker host. Use the existing Compose filename in the first `cp` command.

```bash
cp docker-compose.yml docker-compose.previous.yml
docker stop rinkhals-timelapse
mkdir -p data
backup="timelapse-backup-$(date +%Y%m%d-%H%M%S)"
mkdir -p "$backup"
cp -a snapshots videos "$backup/"
if docker cp rinkhals-timelapse:/app/config.json "$backup/config.json"; then
  if [ ! -e data/config.json ]; then
    cp "$backup/config.json" data/config.json
  fi
fi
docker inspect rinkhals-timelapse --format '{{range .Mounts}}{{println .Source .Destination}}{{end}}'
```

`docker cp` reports a missing file if settings were never saved. Resolve any other copy errors before removing the old container. An existing `data/config.json` takes precedence. Keep `data/` with your backups after upgrading. It contains the settings, print identities and render queue. With custom mounts, set `TIMELAPSE_SNAPSHOTS` and `TIMELAPSE_VIDEOS` to the same host directories before starting the new service.

3. Update the source files and `docker-compose.yml` in the deployment directory from this checkout. Keep your `snapshots/`, `videos/`, `data/`, and `.env` in place. Build the new image before removing the old stopped container so `docker cp` remains available if needed. Use these commands for the cutover:

```bash
docker compose config --quiet
docker compose build --pull rinkhals-timelapse
docker rm rinkhals-timelapse
docker compose up -d --wait --no-build rinkhals-timelapse
docker compose logs --tail=80 rinkhals-timelapse
docker stats --no-stream rinkhals-timelapse
```

The new service keeps `/app/snapshots` and `/app/videos`, including existing thumbnails. Old videos can be played, downloaded, renamed, and deleted. Re-rendering requires a video linked to retained source frames. Previously generated videos lack that link. Legacy snapshots can be rendered manually to create a linked video.

## Configuration

Save printer, capture, video, retry, and retention settings in the dashboard. Set the following host settings in `.env` next to `docker-compose.yml`. Reapply the Compose service to change them.

| Variable | Default | What it controls |
| --- | --- | --- |
| `TIMELAPSE_SNAPSHOTS` | `./snapshots` | Host path for legacy snapshots and per-print frames |
| `TIMELAPSE_VIDEOS` | `./videos` | Host path for completed videos and thumbnails |
| `TIMELAPSE_DATA` | `./data` | Host path for configuration and SQLite state |
| `TIMELAPSE_MEMORY` | `1g` | RAM ceiling of 1 GiB |
| `TIMELAPSE_MEMORY_SWAP` | `1536m` | Combined RAM and swap ceiling of 1536 MiB |
| `TIMELAPSE_CPUS` | `1.5` | CPU quota in cores |
| `TIMELAPSE_PIDS` | `128` | Processes and threads allowed in the container |
| `TIMELAPSE_LOG_SIZE` | `10m` | Rotated Docker log size |
| `TIMELAPSE_LOG_FILES` | `3` | Docker log files retained |
| `TIMELAPSE_BIND` | `0.0.0.0` | Host listener address |
| `TIMELAPSE_PORT` | `5005` | Published port |

A host with swap accounting can use up to 512 MiB of swap at these defaults. [Docker memory and swap limits](https://docs.docker.com/engine/containers/resource_constraints/#--memory-swap-details)

### Capture and rendering

- Layer mode captures changed layers. Time-based mode uses the configured interval in seconds. An interval of `0` uses the G-code estimate and FPS to target roughly 15 seconds of video, with a 5–60 second capture interval and a 15-second fallback when metadata is unavailable.
- A Moonraker history ID identifies the print when available. The monitor otherwise uses the persisted capture session, printer and filename, and observed print counters. The app considers `complete` or a matching completed history record authoritative. During a disconnect it keeps the capture session. If the printer has moved on and completion cannot be verified, the saved frames are available for manual rendering.
- A single worker attempts one FFmpeg render at a time. Defaults are up to 1080p, 30 FPS, CRF 23, two threads, a 30-minute timeout, and one retry. The backoff starts at 15 seconds and doubles, up to three automatic retries. A retry or interrupted render starts the encode again from the saved frames. **Retry** applies current render settings and starts a fresh retry budget. Partial files are excluded from the gallery.
- Frames are retained indefinitely by default. Optional retention prunes per-print frames after successful rendering and the configured number of days. Sources associated with failed, pending, processing, or cancelled jobs remain protected. Legacy flat snapshots and completed videos stay in place until the operator removes them. Capture and encoding report an error below 128 MiB of free space on the respective volume.
- The health endpoint checks the app and background workers. Moonraker and camera outages show in the dashboard. Recent structured events are available through the dashboard and `docker compose logs`.

## Verification

The test workflow runs the same suite on AMD64 and ARM64, including a real 1080p render with Docker resource constraints. To run it on a Docker host from the checkout:

```bash
docker compose build rinkhals-timelapse
docker run --rm --init --network none \
  --memory 1g --memory-swap 1536m --cpus 1.5 --pids-limit 128 \
  -e VERIFY_RENDER_LIMITS=1 -v "$PWD/tests:/tests:ro" \
  rinkhals-timelapse:local python -m unittest discover -s /tests -v
```

The test container uses temporary fixtures for all files. A live printer is unnecessary for this suite.

## License and credits

MIT. Created by aenima1337. Thanks to jbatonnet and the Rinkhals project.
