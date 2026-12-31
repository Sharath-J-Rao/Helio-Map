# HelioRise Connector API (`v1.1`)

Helio Map exposes a token-protected local REST connector on `http://127.0.0.1:8765` so **HelioRise** can pull orthomosaics or trigger jobs without tight coupling.

## Authentication & Origin Allowlist

By default, **wildcard CORS is disabled** and only `http://127.0.0.1:8765` / `http://localhost:8765` are accepted.

To let a browser app on another local origin call the connector, set `HELIOMAP_ALLOWED_ORIGINS` before launching `gui/server.py`:

```powershell
$env:HELIOMAP_ALLOWED_ORIGINS="http://localhost:5173"
python gui\server.py
```

The server prints the per-session `X-HelioMap-Token` at startup when `HELIOMAP_ALLOWED_ORIGINS` is set. Every API call, preview, and artifact download requires either:
- Header: `X-HelioMap-Token: <token>`, or
- Query parameter: `?token=<token>` (for `<img>` and download links).

## Endpoints

| Method | Path | Purpose |
| :--- | :--- | :--- |
| `GET` | `/api/v1/heliorise/health` | Service version, readiness, sensor count, active job flag |
| `GET` | `/api/v1/heliorise/runs` | Lists runs with artifact URLs, EPSG, GSD, NoData & manifest |
| `GET` | `/api/v1/heliorise/runs/<run_id>/artifacts/<file>` | Downloads any GeoTIFF COG, mask, JSON manifest, or preview PNG |
| `POST` | `/api/v1/heliorise/jobs` | Starts an async job (`{ "kind": "stitch" \| "test", "dataset": "m17", "limit": 300, "gsd": 0.10 }`) |
| `POST` | `/api/v1/heliorise/jobs/cancel` | Requests cancellation of the running job |
| `GET` | `/api/v1/heliorise/jobs/current` | Polls active/last job status, stage, progress, and log |

## Output Usage Policy

- Use `primary_measurement_url` (`orthomosaic_measured_cog.tif`) for temperature values (`NEAREST` sampling, true `NoData = -9999.0`).
- Never run radiometric stats on `visual_blend_display_url` (`orthomosaic_visual_blend_cog.tif`, display-only seam blend).
