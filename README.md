# Namma Ooru Vandi (`NammaVandi`)

A mobile-first, dark-mode Progressive Web App (PWA) for **real-time crowdsourced public bus tracking across Chennai & Tamil Nadu**, built with **Django, Django Channels (WebSockets), Daphne, Leaflet.js (OpenStreetMap), and Tailwind CSS**.

> **Zero fake/demo data:** Every moving marker on the map comes strictly from live HTML5 Geolocation GPS fixes sent by real passenger devices. There are no simulation buttons or hardcoded bus positions.

---

## Features

- **Real-time WebSocket tracking (`ws/bus/<route_number>/`)** powered by Django Channels + Daphne.
- **Automatic Redis / InMemory fallback** via `REDIS_URL` environment variable.
- **GPS glitch validation:** Rejects pings with reported or calculated speed `> 100 km/h` or accuracy `> 150 m`.
- **Jitter reduction:** Averages live coordinates (and circular-averages heading) across all active passengers sharing GPS on the same bus.
- **Traffic-resilient ETA:** Maintains a **5-minute rolling moving average speed** per route and computes exact **Haversine distance** to the next upcoming stop along `sequence_order`, with a `15 km/h` minimum fallback when stopped in traffic so ETA is never `NaN` or infinity.
- **Auto-offline detection:** Automatically marks a bus as **Offline / Signal Lost** if no GPS ping arrives for **2 minutes**.
- **Mobile OLED UI:** Full-screen `100dvh` Leaflet map centered on Chennai (`13.0827, 80.2707`) with OpenStreetMap dark CSS filter, smooth marker interpolation, collapsible bottom sheet, and zero horizontal overflow.
- **Resilience:** Exponential-backoff WebSocket reconnection (`2s` → `15s`), **Screen Wake Lock API** while sharing GPS, and inline status/error banners (no `alert()` popups).
- **Installable PWA:** Root-scoped `manifest.json`, Service Worker (`sw.js`), app icons, and `beforeinstallprompt` **Install App** button.

---

## Local Setup

### 1. Create a virtual environment and install dependencies

```bash
python -m venv .venv

# Windows (PowerShell)
.venv\Scripts\Activate.ps1

# macOS / Linux
source .venv/bin/activate

pip install -r requirements.txt
```

### 2. Run database migrations & seed Chennai MTC routes

```bash
python manage.py makemigrations
python manage.py migrate
python manage.py seed_routes
```

`seed_routes` idempotently pre-loads real Chennai MTC routes with ordered stops and timetable intervals (`70V`, `21G`, `M70`, `27B`, `18A`, `570`). When no passenger is sharing live GPS, the app automatically switches to **`SCHEDULED EST.`** mode using the current IST (`Asia/Kolkata`) time, showing the route polyline, stop markers, amber estimated bus marker, and expandable **Stops & Timeline** drawer. When a rider shares live GPS, the UI switches seamlessly to the green **`LIVE GPS`** marker.

### 3. (Optional) Create an admin user to configure bus routes & stops

```bash
python manage.py createsuperuser
```

Add real `BusRoute` entries (e.g., `70V`, `21G`, `M70`) and ordered `BusStop` rows in `/admin/` so the app displays route polylines, next stop names, Haversine distance, and live ETA.

> Even before adding stops, passengers can type any route number (e.g. `70V`) to connect and share/receive live GPS coordinates.

### 4. Start the server (Daphne ASGI runs automatically with `daphne` at the top of `INSTALLED_APPS`)

```bash
python manage.py runserver
```

Or run Daphne directly:

```bash
daphne -b 0.0.0.0 -p 8000 config.asgi:application
```

Open `http://127.0.0.1:8000` in your browser.

---

## HTTPS Requirement for Mobile GPS

Modern mobile browsers (Chrome Android, Safari iOS) **block `navigator.geolocation.watchPosition` and Service Workers / Wake Lock on plain HTTP origins**, except `localhost` and `127.0.0.1`.

- **Desktop testing:** `http://127.0.0.1:8000` or `http://localhost:8000` works directly.
- **Phone testing:** Deploy to Render (free automatic HTTPS) or tunnel local port `8000` through an HTTPS reverse proxy during development.

---

## Environment Variables

Copy `.env.example` as a reference:

| Variable | Default | Description |
| --- | --- | --- |
| `DEBUG` | `True` | Set to `False` in production. |
| `SECRET_KEY` | dev key | Strong random secret key in production. |
| `ALLOWED_HOSTS` | `localhost,127.0.0.1,[::1],.onrender.com,.up.railway.app` | Comma-separated allowed hostnames. |
| `CSRF_TRUSTED_ORIGINS` | local + `*.onrender.com` | Comma-separated trusted HTTPS origins. |
| `DATABASE_URL` | SQLite (`db.sqlite3`) | PostgreSQL connection URL in production. |
| `REDIS_URL` | *(empty → InMemoryChannelLayer)* | Redis URL for multi-worker Channels scaling. |
| `SECURE_SSL_REDIRECT` | `True` when `DEBUG=False` | Redirect HTTP traffic to HTTPS. |

---

## One-Click Deployment on Render

This repository includes `Procfile` and `render.yaml`.

1. Push this project to a GitHub/GitLab repository.
2. Open [Render Dashboard](https://dashboard.render.com/) → **New +** → **Blueprint**.
3. Select your repository — Render automatically detects `render.yaml` and provisions:
   - Python Web Service running `daphne -b 0.0.0.0 -p $PORT config.asgi:application`
   - Free PostgreSQL database (`DATABASE_URL` wired automatically)
   - Automatic HTTPS certificate + `/health/` checks
4. *(Optional)* Add a **Render Key Value (Redis)** instance and uncomment the `REDIS_URL` block in `render.yaml` to scale WebSockets across multiple instances.
5. Open the deployed `https://<your-service>.onrender.com` URL on your phone, tap **Install App**, enter a bus route, and tap **Share Live GPS (I'm on this Bus)** while riding!

---

## Bulk Import All City Routes (GTFS / CSV / OpenStreetMap)

Scale beyond the 6 baseline routes without editing code:

```bash
# 1. Import a standard GTFS zip archive or directory
python manage.py import_gtfs path/to/chennai_gtfs.zip

# 2. Import a simple CSV (route_number,origin,destination,stop_name,latitude,longitude,sequence_order)
python manage.py import_gtfs path/to/routes.csv
python manage.py import_gtfs path/to/routes.csv --clear-old

# 3. Sync Chennai MTC bus route relations directly from OpenStreetMap Overpass API
python manage.py fetch_osm_mtc
```

You can also upload GTFS `.zip` or `.csv` files directly from the browser at **`/admin/tracker/busroute/import/`** (click **Import GTFS / CSV** in Django Admin), verify community-submitted routes, and bulk-export routes/stops to CSV.

---

## Running Tests

```bash
python manage.py test
```
