"""Environment monitor backend.

Readings are stored as one CSV file per local calendar day under data/daily/,
which keeps files small, makes manual inspection easy and lets the history API
serve ranges up to a full year by reading only the days it needs.
"""

from __future__ import annotations

import csv
import io
import math
import os
import secrets
import threading
from collections import OrderedDict
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from flask import Flask, Response, jsonify, request, send_from_directory

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STATIC_DIR = os.path.join(BASE_DIR, "static")
DATA_DIR = os.path.join(BASE_DIR, "data")
DAILY_DIR = os.path.join(DATA_DIR, "daily")
LEGACY_CSV = os.path.join(DATA_DIR, "sensor_history.csv")
API_KEY_FILE = os.path.join(DATA_DIR, "api_key.txt")

LOCAL_TZ = ZoneInfo(os.environ.get("TIMEZONE", "Asia/Kolkata"))
LISTEN_HOST = os.environ.get("HOST", "127.0.0.1")
LISTEN_PORT = int(os.environ.get("PORT", "3005"))

CSV_HEADER = ["timestamp", "temperature", "humidity", "rssi"]

# The firmware reports once a minute; allow three missed reports before the
# dashboard calls the device offline.
REPORT_INTERVAL_SECONDS = 60
OFFLINE_AFTER_SECONDS = 210

# Readings buffered on the device may arrive late, but not arbitrarily so.
MAX_BACKFILL = timedelta(days=7)
MAX_CLOCK_SKEW = timedelta(minutes=5)
MAX_BATCH_SIZE = 240

# range key -> (window length, bucket width). Bucket width is chosen so every
# range yields a few hundred chart points regardless of how long it spans.
RANGES: dict[str, tuple[timedelta, int]] = {
    "1h": (timedelta(hours=1), 60),
    "6h": (timedelta(hours=6), 120),
    "12h": (timedelta(hours=12), 300),
    "24h": (timedelta(hours=24), 300),
    "7d": (timedelta(days=7), 1800),
    "30d": (timedelta(days=30), 7200),
    "90d": (timedelta(days=90), 21600),
    "180d": (timedelta(days=180), 43200),
    "365d": (timedelta(days=365), 86400),
}
DEFAULT_RANGE = "24h"

# Older clients used ?hours=N; keep them working.
LEGACY_HOURS = {1: "1h", 6: "6h", 12: "12h", 24: "24h", 168: "7d", 720: "30d"}

app = Flask(__name__, static_folder=STATIC_DIR)
app.config["MAX_CONTENT_LENGTH"] = 256 * 1024

_write_lock = threading.Lock()
_cache_lock = threading.Lock()
_latest_lock = threading.Lock()
# Roughly 250 KB per cached day, so this caps the parsed-row cache near 15 MB.
CACHED_DAYS = 60
# Summaries are a few hundred bytes each, so a full year stays cached cheaply.
CACHED_SUMMARIES = 400
_day_cache: "OrderedDict[date, tuple[tuple, list]]" = OrderedDict()
_summary_cache: "OrderedDict[date, tuple[tuple, dict]]" = OrderedDict()
_latest: dict | None = None


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def load_api_key() -> str:
    """Use API_KEY from the environment, else a generated key kept on disk."""
    key = os.environ.get("API_KEY", "").strip()
    if key and key != "YOUR_API_KEY":
        return key

    if os.path.exists(API_KEY_FILE):
        with open(API_KEY_FILE, "r", encoding="utf-8") as handle:
            key = handle.read().strip()
        if key:
            return key

    key = secrets.token_urlsafe(32)
    os.makedirs(DATA_DIR, exist_ok=True)
    with open(API_KEY_FILE, "w", encoding="utf-8") as handle:
        handle.write(key + "\n")
    os.chmod(API_KEY_FILE, 0o600)
    print(f"[config] generated new API key -> {API_KEY_FILE}")
    return key


API_KEY = load_api_key()


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def to_iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def parse_timestamp(value: str) -> datetime:
    moment = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment


def local_day(moment: datetime) -> date:
    return moment.astimezone(LOCAL_TZ).date()


def day_path(day: date) -> str:
    return os.path.join(DAILY_DIR, f"{day.isoformat()}.csv")


def dew_point(temperature: float, humidity: float) -> float | None:
    """Magnus-Tetens approximation, valid for the range a DHT11 reports."""
    if humidity <= 0:
        return None
    a, b = 17.62, 243.12
    gamma = (a * temperature) / (b + temperature) + math.log(humidity / 100.0)
    return round((b * gamma) / (a - gamma), 1)


def heat_index(temperature: float, humidity: float) -> float:
    """Rothfusz 'feels like' temperature; below 27 C it adds nothing useful."""
    if temperature < 27:
        return round(temperature, 1)

    t = temperature * 9 / 5 + 32
    hi = (
        -42.379 + 2.04901523 * t + 10.14333127 * humidity
        - 0.22475541 * t * humidity - 0.00683783 * t * t
        - 0.05481717 * humidity * humidity + 0.00122874 * t * t * humidity
        + 0.00085282 * t * humidity * humidity
        - 0.00000199 * t * t * humidity * humidity
    )
    return round((hi - 32) * 5 / 9, 1)


def comfort_label(temperature: float, humidity: float) -> str:
    if humidity >= 70:
        return "Humid"
    if humidity <= 30:
        return "Dry"
    if temperature >= 30:
        return "Hot"
    if temperature <= 18:
        return "Cold"
    return "Comfortable"


# ---------------------------------------------------------------------------
# Storage
# ---------------------------------------------------------------------------

def parse_day_file(path: str) -> list[tuple[datetime, float, float, float | None]]:
    rows: list[tuple[datetime, float, float, float | None]] = []
    try:
        with open(path, "r", newline="", encoding="utf-8") as handle:
            for raw in csv.DictReader(handle):
                try:
                    moment = parse_timestamp(raw["timestamp"])
                    temperature = float(raw["temperature"])
                    humidity = float(raw["humidity"])
                except (KeyError, TypeError, ValueError, AttributeError):
                    continue  # skip malformed lines instead of failing the request
                try:
                    rssi = float(raw.get("rssi") or "")
                except ValueError:
                    rssi = None
                rows.append((moment, temperature, humidity, rssi))
    except FileNotFoundError:
        return []
    return rows


def day_stat(day: date) -> tuple | None:
    """Identity of a day file, used to invalidate caches when it changes."""
    try:
        stat = os.stat(day_path(day))
    except FileNotFoundError:
        return None
    return (stat.st_mtime_ns, stat.st_size)


def read_day(day: date) -> list[tuple[datetime, float, float, float | None]]:
    """Return a day's readings, cached until the underlying file changes."""
    signature = day_stat(day)
    if signature is None:
        with _cache_lock:
            _day_cache.pop(day, None)
        return []

    with _cache_lock:
        cached = _day_cache.get(day)
        if cached and cached[0] == signature:
            _day_cache.move_to_end(day)
            return cached[1]

    rows = parse_day_file(day_path(day))

    with _cache_lock:
        _day_cache[day] = (signature, rows)
        _day_cache.move_to_end(day)
        while len(_day_cache) > CACHED_DAYS:
            _day_cache.popitem(last=False)
    return rows


def day_summary(day: date) -> dict | None:
    """Min/avg/max for one calendar day.

    Cached separately from the raw rows: a finished day never changes, so the
    yearly table stays cheap even once older days fall out of the row cache.
    """
    signature = day_stat(day)
    if signature is None:
        with _cache_lock:
            _summary_cache.pop(day, None)
        return None

    with _cache_lock:
        cached = _summary_cache.get(day)
        if cached and cached[0] == signature:
            _summary_cache.move_to_end(day)
            return cached[1]

    rows = read_day(day)
    if not rows:
        return None

    summary = {
        "day": day.isoformat(),
        "count": len(rows),
        "temperature": summarise([row[1] for row in rows]),
        "humidity": summarise([row[2] for row in rows]),
    }

    with _cache_lock:
        _summary_cache[day] = (signature, summary)
        _summary_cache.move_to_end(day)
        while len(_summary_cache) > CACHED_SUMMARIES:
            _summary_cache.popitem(last=False)
    return summary


def available_days() -> list[date]:
    try:
        names = os.listdir(DAILY_DIR)
    except FileNotFoundError:
        return []

    days = []
    for name in names:
        if not name.endswith(".csv"):
            continue
        try:
            days.append(date.fromisoformat(name[:-4]))
        except ValueError:
            continue
    return sorted(days)


def rewrite_day(day: date, rows: list) -> None:
    """Atomically rewrite a day file, sorted by time and de-duplicated."""
    rows = sorted(rows, key=lambda row: row[0])
    deduped = []
    for row in rows:
        if deduped and deduped[-1][0] == row[0]:
            deduped[-1] = row  # last write wins for an identical timestamp
            continue
        deduped.append(row)

    path = day_path(day)
    tmp_path = f"{path}.tmp"
    with open(tmp_path, "w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(CSV_HEADER)
        for moment, temperature, humidity, rssi in deduped:
            writer.writerow([to_iso(moment), temperature, humidity,
                             "" if rssi is None else int(rssi)])
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp_path, path)


def append_readings(readings: list[tuple[datetime, float, float, float | None]]) -> int:
    """Append readings to their day files, repairing order if they arrive late."""
    if not readings:
        return 0

    grouped: dict[date, list] = {}
    for reading in readings:
        grouped.setdefault(local_day(reading[0]), []).append(reading)

    written = 0
    os.makedirs(DAILY_DIR, exist_ok=True)

    with _write_lock:
        for day, items in grouped.items():
            existing = read_day(day)
            last_seen = existing[-1][0] if existing else None
            out_of_order = last_seen is not None and any(
                item[0] <= last_seen for item in items
            )

            if out_of_order:
                rewrite_day(day, existing + items)
            else:
                path = day_path(day)
                new_file = not os.path.exists(path) or os.path.getsize(path) == 0
                with open(path, "a", newline="", encoding="utf-8") as handle:
                    writer = csv.writer(handle)
                    if new_file:
                        writer.writerow(CSV_HEADER)
                    for moment, temperature, humidity, rssi in sorted(items, key=lambda row: row[0]):
                        writer.writerow([to_iso(moment), temperature, humidity,
                                         "" if rssi is None else int(rssi)])
                    handle.flush()
                    os.fsync(handle.fileno())
            written += len(items)

    return written


def iter_rows(start: datetime, end: datetime):
    """Yield readings in [start, end], touching only the day files that overlap."""
    day = local_day(start) - timedelta(days=1)
    final_day = local_day(end) + timedelta(days=1)

    while day <= final_day:
        for row in read_day(day):
            if start <= row[0] <= end:
                yield row
        day += timedelta(days=1)


def collect(start: datetime, end: datetime) -> list[tuple[datetime, float, float, float | None]]:
    return sorted(iter_rows(start, end), key=lambda row: row[0])


def migrate_legacy_csv() -> None:
    """Split the original single-file history into per-day files, once."""
    if not os.path.exists(LEGACY_CSV):
        return

    rows = parse_day_file(LEGACY_CSV)
    if rows:
        grouped: dict[date, list] = {}
        for row in rows:
            grouped.setdefault(local_day(row[0]), []).append(row)

        os.makedirs(DAILY_DIR, exist_ok=True)
        for day, items in grouped.items():
            rewrite_day(day, read_day(day) + items)

    os.replace(LEGACY_CSV, LEGACY_CSV + ".migrated")
    print(f"[migrate] imported {len(rows)} legacy readings into {DAILY_DIR}")


def load_latest_from_disk() -> None:
    global _latest
    for day in reversed(available_days()):
        rows = read_day(day)
        if rows:
            moment, temperature, humidity, rssi = rows[-1]
            _latest = {
                "timestamp": moment,
                "temperature": temperature,
                "humidity": humidity,
                "rssi": rssi,
            }
            return


# ---------------------------------------------------------------------------
# Aggregation
# ---------------------------------------------------------------------------

def summarise(values: list[float]) -> dict:
    if not values:
        return {"min": None, "max": None, "avg": None}
    return {
        "min": round(min(values), 1),
        "max": round(max(values), 1),
        "avg": round(sum(values) / len(values), 1),
    }


def align_start(start: datetime, width: int) -> datetime:
    """Snap a window start down to a bucket boundary in local time.

    Without this, day-wide buckets would begin at whatever time of day the
    request happened to be made instead of at local midnight.
    """
    offset = start.astimezone(LOCAL_TZ).utcoffset().total_seconds()
    aligned = math.floor((start.timestamp() + offset) / width) * width - offset
    return datetime.fromtimestamp(aligned, tz=timezone.utc)


def bucket_rows(rows: list, start: datetime, end: datetime, width: int) -> list[dict]:
    """Group readings into fixed-width buckets, emitting nulls for gaps."""
    total = max(1, math.ceil((end - start).total_seconds() / width))
    slots: list[dict | None] = [None] * total

    for moment, temperature, humidity, _ in rows:
        index = int((moment - start).total_seconds() // width)
        index = min(max(index, 0), total - 1)
        slot = slots[index]
        if slot is None:
            slots[index] = {
                "n": 1,
                "t_sum": temperature, "t_min": temperature, "t_max": temperature,
                "h_sum": humidity, "h_min": humidity, "h_max": humidity,
            }
        else:
            slot["n"] += 1
            slot["t_sum"] += temperature
            slot["t_min"] = min(slot["t_min"], temperature)
            slot["t_max"] = max(slot["t_max"], temperature)
            slot["h_sum"] += humidity
            slot["h_min"] = min(slot["h_min"], humidity)
            slot["h_max"] = max(slot["h_max"], humidity)

    points = []
    for index, slot in enumerate(slots):
        moment = start + timedelta(seconds=index * width)
        if slot is None:
            points.append({
                "t": to_iso(moment), "n": 0,
                "temperature": None, "temperature_min": None, "temperature_max": None,
                "humidity": None, "humidity_min": None, "humidity_max": None,
            })
            continue
        points.append({
            "t": to_iso(moment),
            "n": slot["n"],
            "temperature": round(slot["t_sum"] / slot["n"], 1),
            "temperature_min": round(slot["t_min"], 1),
            "temperature_max": round(slot["t_max"], 1),
            "humidity": round(slot["h_sum"] / slot["n"], 1),
            "humidity_min": round(slot["h_min"], 1),
            "humidity_max": round(slot["h_max"], 1),
        })
    return points


def latest_payload() -> dict:
    # Bind once: a concurrent POST can replace _latest between attribute reads.
    snapshot = _latest

    if snapshot is None:
        return {
            "ok": False,
            "status": "waiting_for_device",
            "online": False,
            "report_interval_seconds": REPORT_INTERVAL_SECONDS,
            "offline_after_seconds": OFFLINE_AFTER_SECONDS,
        }

    moment = snapshot["timestamp"]
    temperature = snapshot["temperature"]
    humidity = snapshot["humidity"]
    rssi = snapshot["rssi"]
    age = (utc_now() - moment).total_seconds()

    # Trend over the last half hour, against the reading closest to that mark.
    reference = moment - timedelta(minutes=30)
    trend_t = trend_h = None
    window = collect(reference - timedelta(minutes=5), reference + timedelta(minutes=5))
    if window:
        past = min(window, key=lambda row: abs((row[0] - reference).total_seconds()))
        trend_t = round(temperature - past[1], 1)
        trend_h = round(humidity - past[2], 1)

    return {
        "ok": True,
        "online": age <= OFFLINE_AFTER_SECONDS,
        "timestamp": to_iso(moment),
        "age_seconds": int(age),
        "temperature": temperature,
        "humidity": humidity,
        "dew_point": dew_point(temperature, humidity),
        "feels_like": heat_index(temperature, humidity),
        "comfort": comfort_label(temperature, humidity),
        "rssi": None if rssi is None else int(rssi),
        "trend": {"temperature": trend_t, "humidity": trend_h},
        "report_interval_seconds": REPORT_INTERVAL_SECONDS,
        "offline_after_seconds": OFFLINE_AFTER_SECONDS,
    }


def parse_reading(item: dict, now: datetime) -> tuple[datetime, float, float, float | None]:
    temperature = float(item["temperature"])
    humidity = float(item["humidity"])

    if not math.isfinite(temperature) or not math.isfinite(humidity):
        raise ValueError("sensor values must be finite numbers")
    if not -40 <= temperature <= 85:
        raise ValueError("temperature out of sensor range")
    if not 0 <= humidity <= 100:
        raise ValueError("humidity must be between 0 and 100")

    raw_ts = item.get("ts")
    if raw_ts in (None, "", 0):
        moment = now
    else:
        # fromtimestamp raises OverflowError/OSError on absurd values.
        try:
            moment = datetime.fromtimestamp(int(raw_ts), tz=timezone.utc)
        except (OverflowError, OSError):
            raise ValueError("timestamp is out of range")
        if moment > now + MAX_CLOCK_SKEW:
            raise ValueError("timestamp is in the future")
        if moment < now - MAX_BACKFILL:
            raise ValueError("timestamp is too old to accept")

    rssi = item.get("rssi")
    rssi = float(rssi) if isinstance(rssi, (int, float)) and not isinstance(rssi, bool) else None

    return (moment.replace(microsecond=0), round(temperature, 1), round(humidity, 1), rssi)


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

@app.get("/")
def dashboard():
    return send_from_directory(STATIC_DIR, "index.html")


@app.get("/healthz")
def healthz():
    return jsonify({"ok": True, "time": to_iso(utc_now())})


@app.post("/api/data")
def receive_data():
    global _latest

    # compare_digest rejects non-ASCII str, so compare raw bytes instead.
    provided = request.headers.get("X-API-Key", "").encode("utf-8", "replace")
    if not secrets.compare_digest(provided, API_KEY.encode("utf-8")):
        return jsonify({"error": "unauthorized"}), 401

    body = request.get_json(silent=True)

    if isinstance(body, list):
        items = body
    elif isinstance(body, dict):
        items = body["readings"] if isinstance(body.get("readings"), list) else [body]
    else:
        return jsonify({"error": "body must be a JSON object or array"}), 400

    if not items:
        return jsonify({"error": "no readings supplied"}), 400
    if len(items) > MAX_BATCH_SIZE:
        return jsonify({"error": f"at most {MAX_BATCH_SIZE} readings per request"}), 400

    now = utc_now()
    parsed = []
    rejected = 0
    for item in items:
        if not isinstance(item, dict):
            rejected += 1
            continue
        try:
            parsed.append(parse_reading(item, now))
        except (KeyError, TypeError, ValueError):
            rejected += 1

    if not parsed:
        return jsonify({"error": "no valid readings in request", "rejected": rejected}), 400

    append_readings(parsed)

    newest = max(parsed, key=lambda row: row[0])
    with _latest_lock:
        if _latest is None or newest[0] >= _latest["timestamp"]:
            _latest = {
                "timestamp": newest[0],
                "temperature": newest[1],
                "humidity": newest[2],
                "rssi": newest[3],
            }

    return jsonify({
        "ok": True,
        "accepted": len(parsed),
        "rejected": rejected,
        "server_time": int(now.timestamp()),
        "next_interval_seconds": REPORT_INTERVAL_SECONDS,
    }), 200


@app.get("/api/data")
def get_latest_data():
    return jsonify(latest_payload())


@app.get("/api/history")
def get_history():
    key = request.args.get("range")

    if key is None and "hours" in request.args:
        try:
            key = LEGACY_HOURS.get(int(request.args["hours"]))
        except ValueError:
            key = None

    key = key or DEFAULT_RANGE
    if key not in RANGES:
        return jsonify({"error": f"range must be one of {', '.join(RANGES)}"}), 400

    window, width = RANGES[key]
    end = utc_now()
    start = align_start(end - window, width)

    rows = collect(start, end)
    temperatures = [row[1] for row in rows]
    humidities = [row[2] for row in rows]

    return jsonify({
        "range": key,
        "start": to_iso(start),
        "end": to_iso(end),
        "interval_seconds": width,
        "count": len(rows),
        "stats": {
            "temperature": summarise(temperatures),
            "humidity": summarise(humidities),
        },
        "points": bucket_rows(rows, start, end, width),
    })


@app.get("/api/ranges")
def get_ranges():
    days = available_days()
    return jsonify({
        "ranges": list(RANGES),
        "default": DEFAULT_RANGE,
        "timezone": str(LOCAL_TZ),
        "first_day": days[0].isoformat() if days else None,
        "last_day": days[-1].isoformat() if days else None,
        "day_count": len(days),
    })


@app.get("/api/daily")
def get_daily():
    """Per-calendar-day min/avg/max for the `days` days before `before`, newest first."""
    try:
        days = int(request.args.get("days", "30"))
    except ValueError:
        return jsonify({"error": "days must be an integer"}), 400
    days = max(1, min(days, 366))

    before_arg = request.args.get("before")
    try:
        if before_arg:
            before = date.fromisoformat(before_arg)
        else:
            before = utc_now().astimezone(LOCAL_TZ).date() + timedelta(days=1)
        start = before - timedelta(days=days)
    except (ValueError, OverflowError):
        return jsonify({"error": "before must be a date formatted as YYYY-MM-DD"}), 400

    summary = []
    for offset in range(1, days + 1):
        entry = day_summary(before - timedelta(days=offset))
        if entry is not None:
            summary.append(entry)

    # Start the next page at the newest older day with data, so gaps never yield an empty page.
    older = [day for day in available_days() if day < start]
    next_before = (older[-1] + timedelta(days=1)).isoformat() if older else None

    return jsonify({"days": summary, "next_before": next_before})


@app.get("/api/export")
def export_csv():
    """Download raw readings as CSV for a single day or a supported range."""
    day_arg = request.args.get("day")

    if day_arg:
        try:
            day = date.fromisoformat(day_arg)
        except ValueError:
            return jsonify({"error": "day must be formatted as YYYY-MM-DD"}), 400
        rows = iter(read_day(day))
        filename = f"sensor-{day.isoformat()}.csv"
    else:
        key = request.args.get("range", DEFAULT_RANGE)
        if key not in RANGES:
            return jsonify({"error": f"range must be one of {', '.join(RANGES)}"}), 400
        end = utc_now()
        rows = iter_rows(end - RANGES[key][0], end)
        filename = f"sensor-{key}.csv"

    def generate():
        # Stream in chunks so a year of readings never lands in memory at once.
        buffer = io.StringIO()
        writer = csv.writer(buffer)
        writer.writerow(CSV_HEADER)

        for moment, temperature, humidity, rssi in rows:
            writer.writerow([to_iso(moment), temperature, humidity,
                             "" if rssi is None else int(rssi)])
            if buffer.tell() >= 64 * 1024:
                yield buffer.getvalue()
                buffer.seek(0)
                buffer.truncate(0)

        yield buffer.getvalue()

    return Response(
        generate(),
        mimetype="text/csv",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.errorhandler(404)
def not_found(_error):
    return jsonify({"error": "not found"}), 404


@app.after_request
def no_store(response: Response) -> Response:
    if request.path.startswith("/api/"):
        response.headers.setdefault("Cache-Control", "no-store")
    return response


def bootstrap() -> None:
    os.makedirs(DAILY_DIR, exist_ok=True)
    migrate_legacy_csv()
    load_latest_from_disk()


bootstrap()


if __name__ == "__main__":
    print(f"[server] listening on http://{LISTEN_HOST}:{LISTEN_PORT}")
    app.run(host=LISTEN_HOST, port=LISTEN_PORT)
