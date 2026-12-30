FeatherMap Internal & Data Folder (DO NOT DELETE)
=================================================
Everything FeatherMap needs and creates is automatically kept here
so your project folder stays clean and nothing is deleted by mistake:

  inputs/      - Drop your DJI M3T R-JPEG flight strip here
  outputs/     - Finished measured GeoTIFF, continuous COG, masks & manifest
  quarantine/  - Reports for skipped/corrupt/unsupported frames
  cache/       - Reusable decoded Float32 frames from DJI Thermal SDK
  logs/        - Run logs
  runtime/     - Temporary working files (auto-cleaned)
  models/      - Future optional ONNX weights (Phase 4, deferred)
