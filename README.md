# T_H_Mon

A temperature and humidity monitor: an ESP32 + DHT11 sensor node, a self-hosted
Flask backend, and a live web dashboard.

```
ESP32 + DHT11 ──HTTPS POST /api/data──▶ reverse proxy (TLS) ──▶ Flask app ──▶ data/daily/YYYY-MM-DD.csv
                                                                    ▲
browser ─────────────────GET / and /api/*───────────────────────────┘
```

## Features

**Firmware** (`sketch.ino`)

- One reading per wall-clock minute, taken as the median of 5 DHT11 samples
  2 s apart. Samples outside what a DHT11 can physically report are discarded.
- Readings queue in a 180-slot RAM ring buffer (3 hours) and upload in batches
  of up to 60, so a Wi-Fi or server outage doesn't leave a hole in the history.
  When the buffer is full the oldest reading is overwritten.
- Retries back off exponentially from 15 s to 10 min. Batches the server
  rejects outright (400 / 401 / 413) are dropped rather than retried forever.
- TLS is verified against a pinned root certificate (GTS Root R4). Time comes
  from NTP and is resynced every 6 hours.
- Restarts itself if Wi-Fi stays down for 15 minutes, and logs a health summary
  (uploaded, queued, dropped, free heap, RSSI) every 15 minutes.

**Server** (`app.py`)

- `POST /api/data` is authenticated with an `X-API-Key` header, compared in
  constant time. Accepts one reading, an array, or `{"readings": [...]}`, up to
  240 per request.
- Readings are stored as one CSV file per local calendar day. Late or
  out-of-order readings (up to 7 days old) are merged in with an atomic
  rewrite and de-duplicated by timestamp.
- History from 1 hour to 1 year, bucketed so every range returns a few hundred
  chart points with min / avg / max per bucket and nulls for gaps.
- Derived values: dew point, heat index ("feels like"), a comfort label, the
  30-minute trend, and online / offline status (offline after 3.5 minutes
  without a report).
- Parsed day files and daily summaries are cached and invalidated when the
  file changes, so long ranges only read the days they need.
- CSV export is streamed in chunks, for a range or a single day.

**Dashboard** (`static/index.html`)

- Live temperature, humidity, dew point and feels-like, with device status and
  Wi-Fi signal.
- Temperature and humidity charts (Chart.js) with a min/max band, from 1 hour
  to 1 year.
- Daily history table covering the last 30 days, with older data loaded 30 days
  at a time and a per-day CSV download.
- Light / dark theme and polling timed to the device's next report. No build
  step.

## Hardware

| | |
|---|---|
| DHT11 data | GPIO 15 |
| Status LED (blinks on each accepted upload) | GPIO 2 (on-board LED on most dev boards) |

Power the DHT11 from 3.3 V. A bare sensor (not a breakout module) needs a
10 kΩ pull-up on the data line.

## Setup

### Server

Python 3.9+.

```bash
python3 -m venv venv
venv/bin/pip install flask gunicorn
venv/bin/gunicorn --workers 1 --bind 127.0.0.1:3005 app:app
```

Keep a single worker: the latest reading and the write lock live in process
memory.

On first start the server generates an API key and saves it to
`data/api_key.txt`, unless `API_KEY` is set. The device must send the same key.

| Variable | Default | |
|---|---|---|
| `API_KEY` | generated, saved to `data/api_key.txt` | key the device sends as `X-API-Key` |
| `TIMEZONE` | `Asia/Kolkata` | where each day file starts and ends |
| `HOST` | `127.0.0.1` | bind address for `python app.py` |
| `PORT` | `3005` | port for `python app.py` |

The app only listens on localhost. Expose it through a reverse proxy that
terminates HTTPS.

### Firmware

1. Install the ESP32 board package and the **DHTesp** library
   ("DHT sensor library for ESPx").
2. Copy `secrets.example.h` to `secrets.h` and fill in your Wi-Fi credentials
   and the API key from `data/api_key.txt`. `secrets.h` is gitignored.
3. Set `HOST` in `sketch.ino` to your server's domain. The sketch only trusts
   GTS Root R4; if your certificate chains to a different root, replace
   `ROOT_CA`.
4. Flash it and watch the serial monitor at 115200 baud.

The Arduino IDE expects the `.ino` to be named after its folder, so copy
`sketch.ino` and `secrets.h` into a folder called `sketch/` before opening it.

## API

| Method | Path | |
|---|---|---|
| `POST` | `/api/data` | upload readings (requires `X-API-Key`) |
| `GET` | `/api/data` | latest reading with dew point, feels-like, comfort, trend and online status |
| `GET` | `/api/history?range=24h` | bucketed series: `1h` `6h` `12h` `24h` `7d` `30d` `90d` `180d` `365d` |
| `GET` | `/api/daily?days=30&before=YYYY-MM-DD` | per-day min / avg / max for the `days` (max 366) before `before` (default: through today), newest first; pass the returned `next_before` to page back |
| `GET` | `/api/ranges` | supported ranges, timezone and the span of stored data |
| `GET` | `/api/export?range=7d` or `?day=YYYY-MM-DD` | raw readings as CSV |
| `GET` | `/healthz` | liveness check |

Upload body:

```json
{
  "readings": [
    { "ts": 1797984000, "temperature": 24.6, "humidity": 58.0, "rssi": -61 }
  ]
}
```

`ts` is Unix seconds; omit it to use the server's time. Readings more than
7 days old or more than 5 minutes in the future are rejected, as are
temperatures outside −40…85 °C and humidity outside 0…100 %.

To send a test reading:

```bash
curl -X POST http://127.0.0.1:3005/api/data \
  -H "X-API-Key: $(cat data/api_key.txt)" \
  -H "Content-Type: application/json" \
  -d '{"temperature": 24.6, "humidity": 58}'
```

## Storage

One file per local day in `data/daily/`. Timestamps are UTC; files are split
at local midnight (`TIMEZONE`).

```
timestamp,temperature,humidity,rssi
2026-12-22T18:30:00Z,24.6,58.0,-61
```

`data/` is gitignored — it holds the readings and the API key.

## Files

```
app.py               Flask backend: ingest, storage, history, export
static/index.html    dashboard
sketch.ino           ESP32 firmware
secrets.example.h    template for secrets.h (Wi-Fi credentials + API key)
```
