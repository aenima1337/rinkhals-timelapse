import json
import os
from pathlib import Path
from urllib.parse import urlsplit


DEFAULTS = {
    "printer_ip": "10.10.10.99", "camera_url": "", "mode": "layer", "interval": 0,
    "resolution": "1080", "fps": 30, "quality": 23, "threads": 2,
    "timeout": 1800, "retries": 1, "retention_days": 0,
}
RANGES = {
    "interval": (0, 3600), "fps": (1, 60), "quality": (16, 35), "threads": (1, 2),
    "timeout": (5, 14400), "retries": (0, 3), "retention_days": (0, 3650),
}


def printer_host(value):
    value = value.strip()
    if value.count(":") > 1 and not value.startswith("["):
        value = f"[{value}]"
    parsed = urlsplit(f"//{value}")
    if (not parsed.hostname or parsed.netloc != value or parsed.username or
            parsed.password or parsed.port or any(c.isspace() for c in value) or
            parsed.path or parsed.query or parsed.fragment):
        raise ValueError("Enter a printer IP address or hostname without a port.")
    return value


def camera_url(config):
    return config["camera_url"] or f"http://{printer_host(config['printer_ip'])}/webcam/?action=snapshot"


def validated_settings(old, changes):
    config = {**old, **{key: changes[key] for key in DEFAULTS if key in changes}}
    config["printer_ip"] = printer_host(str(config["printer_ip"]))
    config["camera_url"] = str(config["camera_url"]).strip()
    parsed = urlsplit(camera_url(config))
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError("Enter an HTTP or HTTPS camera snapshot URL.")
    if config["mode"] not in ("layer", "time"):
        raise ValueError("Choose layer change or time-based capture.")
    if config["resolution"] not in ("480", "720", "1080"):
        raise ValueError("Choose 480p, 720p, or 1080p.")
    for key, (minimum, maximum) in RANGES.items():
        try:
            value = int(config[key])
            if not minimum <= value <= maximum:
                raise ValueError
        except (ValueError, TypeError):
            raise ValueError(f"{key.replace('_', ' ').capitalize()} must be {minimum} to {maximum}.") from None
        config[key] = value
    return config


def atomic_write(path, data):
    temp = path.with_name(f".{path.name}.tmp")
    try:
        with temp.open("wb") as file:
            file.write(data)
            file.flush()
            os.fsync(file.fileno())
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)


def paths():
    state = Path(os.environ.get("STATE_DIR", "data")).resolve()
    return (state, Path(os.environ.get("SNAPSHOT_DIR", "snapshots")).resolve(),
            Path(os.environ.get("VIDEO_DIR", "videos")).resolve(),
            Path(os.environ.get("CONFIG_FILE", state / "config.json")).resolve())


def load_settings(path):
    legacy = Path("config.json")
    if not path.exists() and legacy.is_file():
        atomic_write(path, legacy.read_bytes())
    return validated_settings(DEFAULTS, json.loads(path.read_text(encoding="utf-8")) if path.exists() else {})
