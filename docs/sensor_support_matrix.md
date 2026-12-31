# Sensor Support Matrix (S0–S4)

Honest per-camera status following the **FeatherMap v17.3 Implementation Guide** (recognizing a file is NOT the same as decoding and verifying it):

- **S0:** Unsupported / not registered
- **S1:** Metadata / model recognized in registry
- **S2:** Decoder path implemented (awaits real sample parity test)
- **S3:** Bench decode verified against official vendor SDK/oracle on real sample frame(s)
- **S4:** Field-validated with calibrated temperature reference targets + independent checkpoints

| Vendor | Model | Resolution | Decoder Backend | Level | Evidence / Blocker |
| :--- | :--- | :--- | :--- | :--- | :--- |
| DJI | **M3T** | 640×512 | DJI Thermal SDK v1.7 (`dji_irp`) | **S3** | Real flights decoded (`IR` + `M17`); awaits ground reference targets & surveyed GCPs for S4 |
| DJI | M3TD | 640×512 | DJI Thermal SDK v1.7 | S2 | Registered & SDK path shared; awaits real M3TD sample |
| DJI | M30T | 640×512 | DJI Thermal SDK v1.7 | S2 | Registered & SDK path shared; awaits real M30T sample |
| DJI | M4T | 640×512 | DJI Thermal SDK v1.7 | S2 | Registered & SDK path shared; awaits real M4T sample |
| DJI | H20T | 640×512 | DJI Thermal SDK v1.7 | S2 | Registered & SDK path shared; awaits real H20T sample |
| DJI | H20N | 640×512 | DJI Thermal SDK v1.7 | S2 | Registered & SDK path shared; awaits real H20N sample |
| DJI | H30T | 1280×1024 | DJI Thermal SDK v1.7 | S2 | Registered & SDK path shared; awaits real H30T sample |
| DJI | M2EA | 640×512 | DJI Thermal SDK v1.7 | S2 | Registered & SDK path shared; awaits real M2EA sample |
| DJI | XTS | 640×512 | DJI Thermal SDK v1.7 | S2 | Registered & SDK path shared; awaits real XTS sample |
| FLIR | Vue Pro R | 640×512 | Planck FFF (`flir_planck.rs`) | S2 | Planck formula tested synthetically; awaits real FFF sample |
| FLIR | Duo Pro R | 640×512 | Planck FFF (`flir_planck.rs`) | S2 | Planck formula tested synthetically; awaits real FFF sample |
| FLIR | Hadron 640R | 640×512 | Radiometric TIFF | S1 | Recognized only; awaits real TIFF sample |
| FLIR | TZ20-R | 640×512 | Radiometric TIFF | S1 | Recognized only; awaits real TIFF sample |
| FLIR | XT2 | 640×512 | Planck FFF (`flir_planck.rs`) | S2 | Planck formula tested synthetically; awaits real XT2 sample |
| FLIR | XT | 640×512 | Planck FFF (`flir_planck.rs`) | S2 | Planck formula tested synthetically; awaits real XT sample |
| Sentera | Multispectral | — | — | S0 | Unsupported / deferred pending sample data |
