# HelioRise Connector API (`v1.0`)

Helio Map exposes a lightweight, CORS-enabled local REST connector on `http://127.0.0.1:8765` so **HelioRise** can pull defensible orthomosaics or trigger jobs without tight coupling.

## Endpoints

| Method | Path | Purpose |
| :--- | :--- | :--- |
| `GET` | `/api/v1/heliorise/health` | Service status, engine readiness, sensor count, active job flag |
| `GET` | `/api/v1/heliorise/runs` | Lists all completed runs with artifact URLs, EPSG, GSD, NoData & manifest |
| `GET` | `/api/v1/heliorise/runs/<run_id>/artifacts/<file>` | Downloads any GeoTIFF COG, mask, JSON manifest, or preview PNG |
| `POST` | `/api/v1/heliorise/jobs` | Starts an async job (`{ "kind": "stitch_cached" \| "test", "gsd": 0.10 }`) |
| `GET` | `/api/v1/heliorise/jobs/current` | Polls active/last job status, stage, progress, and log |

## Mandatory Radiometric Defensibility Contract

When HelioRise consumes a Helio Map run for **defect detection, thresholding, or temperature statistics**:
- **Use `primary_measurement_url` (`orthomosaic_measured_cog.tif`)**, which preserves true `NoData` (`-9999.0`) and `NEAREST` source samples.
- If displaying or sampling `continuous_display_url` (`orthomosaic_continuous_cog.tif`), **always mask `estimated_fill_mask_u8 == 0`** before computing any temperature statistics.
