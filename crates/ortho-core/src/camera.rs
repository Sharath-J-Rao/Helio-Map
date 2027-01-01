use crate::error::OrthoError;
use crate::types::{UtmCoord, Wgs84Coord};
use serde::{Deserialize, Serialize};

const WGS84_A: f64 = 6_378_137.0;
const WGS84_F: f64 = 1.0 / 298.257_223_563;
const WGS84_E2: f64 = WGS84_F * (2.0 - WGS84_F);
const UTM_K0: f64 = 0.9996;

/// Pinhole camera intrinsics in pixels.
#[derive(Debug, Clone, Copy, PartialEq, Serialize, Deserialize)]
pub struct PinholeIntrinsics {
    pub fx: f64,
    pub fy: f64,
    pub cx: f64,
    pub cy: f64,
    pub width: u32,
    pub height: u32,
}

impl PinholeIntrinsics {
    pub fn new(
        fx: f64,
        fy: f64,
        cx: f64,
        cy: f64,
        width: u32,
        height: u32,
    ) -> Result<Self, OrthoError> {
        if !fx.is_finite() || !fy.is_finite() || !cx.is_finite() || !cy.is_finite()
            || fx <= 0.0 || fy <= 0.0 || width == 0 || height == 0
        {
            return Err(OrthoError::InvalidIntrinsics(format!(
                "fx={fx}, fy={fy}, width={width}, height={height}"
            )));
        }
        Ok(Self {
            fx,
            fy,
            cx,
            cy,
            width,
            height,
        })
    }
}

/// Validates WGS84 UTM domain (`-80 <= lat <= 84`, `-180 <= lon <= 180`) and selects EPSG code.
/// Does NOT silently clamp out-of-domain coordinates into misleading zones.
pub fn auto_detect_utm_epsg(
    mean_lat_deg: f64,
    mean_lon_deg: f64,
) -> Result<(u8, bool, u32), OrthoError> {
    if !mean_lat_deg.is_finite()
        || !mean_lon_deg.is_finite()
        || !(-80.0..=84.0).contains(&mean_lat_deg)
        || !(-180.0..=180.0).contains(&mean_lon_deg)
    {
        return Err(OrthoError::InvalidUtmDomain {
            lat: mean_lat_deg,
            lon: mean_lon_deg,
        });
    }
    let raw_zone = ((mean_lon_deg + 180.0) / 6.0).floor() as i32 + 1;
    let standard_zone = raw_zone.clamp(1, 60) as u8;
    // Official UTM zone exceptions: Norway (zone 32V) and Svalbard
    // (zones 31X, 33X, 35X, 37X). All other locations use standard 6° zones.
    let zone = if (56.0..64.0).contains(&mean_lat_deg)
        && (3.0..12.0).contains(&mean_lon_deg)
    {
        32
    } else if (72.0..=84.0).contains(&mean_lat_deg) {
        if (0.0..9.0).contains(&mean_lon_deg) {
            31
        } else if (9.0..21.0).contains(&mean_lon_deg) {
            33
        } else if (21.0..33.0).contains(&mean_lon_deg) {
            35
        } else if (33.0..42.0).contains(&mean_lon_deg) {
            37
        } else {
            standard_zone
        }
    } else {
        standard_zone
    };
    let is_north = mean_lat_deg >= 0.0;
    let epsg = if is_north {
        32600 + u32::from(zone)
    } else {
        32700 + u32::from(zone)
    };
    Ok((zone, is_north, epsg))
}

/// Converts WGS84 `(lat_deg, lon_deg)` to WGS84 UTM (Snyder Transverse Mercator series).
pub fn wgs84_to_utm(coord: Wgs84Coord, forced_zone: Option<u8>) -> Result<UtmCoord, OrthoError> {
    let (auto_zone, is_north, _) = auto_detect_utm_epsg(coord.lat_deg, coord.lon_deg)?;
    let zone = forced_zone.unwrap_or(auto_zone);
    if !(1..=60).contains(&zone) {
        return Err(OrthoError::InvalidUtmDomain {
            lat: coord.lat_deg,
            lon: coord.lon_deg,
        });
    }
    let lat = coord.lat_deg.to_radians();
    let lon = coord.lon_deg.to_radians();
    let lon0 = (f64::from(zone - 1) * 6.0 - 180.0 + 3.0).to_radians();

    let ep2 = WGS84_E2 / (1.0 - WGS84_E2);
    let sin_lat = lat.sin();
    let cos_lat = lat.cos();
    let tan_lat = lat.tan();

    let n = WGS84_A / (1.0 - WGS84_E2 * sin_lat * sin_lat).sqrt();
    let t = tan_lat * tan_lat;
    let c = ep2 * cos_lat * cos_lat;
    let a = cos_lat * (lon - lon0);

    let e4 = WGS84_E2 * WGS84_E2;
    let e6 = e4 * WGS84_E2;
    let m = WGS84_A
        * ((1.0 - WGS84_E2 / 4.0 - 3.0 * e4 / 64.0 - 5.0 * e6 / 256.0) * lat
            - (3.0 * WGS84_E2 / 8.0 + 3.0 * e4 / 32.0 + 45.0 * e6 / 1024.0) * (2.0 * lat).sin()
            + (15.0 * e4 / 256.0 + 45.0 * e6 / 1024.0) * (4.0 * lat).sin()
            - (35.0 * e6 / 3072.0) * (6.0 * lat).sin());

    let easting = UTM_K0
        * n
        * (a + (1.0 - t + c) * a.powi(3) / 6.0
            + (5.0 - 18.0 * t + t * t + 72.0 * c - 58.0 * ep2) * a.powi(5) / 120.0)
        + 500_000.0;

    let mut northing = UTM_K0
        * (m + n
            * tan_lat
            * (a * a / 2.0
                + (5.0 - t + 9.0 * c + 4.0 * c * c) * a.powi(4) / 24.0
                + (61.0 - 58.0 * t + t * t + 600.0 * c - 330.0 * ep2) * a.powi(6) / 720.0));
    if !is_north {
        northing += 10_000_000.0;
    }

    let epsg = if is_north {
        32600 + u32::from(zone)
    } else {
        32700 + u32::from(zone)
    };
    Ok(UtmCoord {
        easting,
        northing,
        zone,
        is_north,
        epsg,
    })
}

/// Converts WGS84 UTM `(easting, northing, zone, is_north)` back to WGS84 `(lat_deg, lon_deg)`.
pub fn utm_to_wgs84(utm: UtmCoord) -> Result<(f64, f64), OrthoError> {
    if !(1..=60).contains(&utm.zone) {
        return Err(OrthoError::InvalidUtmDomain { lat: 0.0, lon: 0.0 });
    }
    let x = utm.easting - 500_000.0;
    let y = if utm.is_north {
        utm.northing
    } else {
        utm.northing - 10_000_000.0
    };
    let e4 = WGS84_E2 * WGS84_E2;
    let e6 = e4 * WGS84_E2;
    let e1 = (1.0 - (1.0 - WGS84_E2).sqrt()) / (1.0 + (1.0 - WGS84_E2).sqrt());
    let ep2 = WGS84_E2 / (1.0 - WGS84_E2);

    let m = y / UTM_K0;
    let mu = m / (WGS84_A * (1.0 - WGS84_E2 / 4.0 - 3.0 * e4 / 64.0 - 5.0 * e6 / 256.0));
    let phi1 = mu
        + (3.0 * e1 / 2.0 - 27.0 * e1.powi(3) / 32.0) * (2.0 * mu).sin()
        + (21.0 * e1 * e1 / 16.0 - 55.0 * e1.powi(4) / 32.0) * (4.0 * mu).sin()
        + (151.0 * e1.powi(3) / 96.0) * (6.0 * mu).sin();

    let sin1 = phi1.sin();
    let cos1 = phi1.cos();
    let tan1 = phi1.tan();
    let n1 = WGS84_A / (1.0 - WGS84_E2 * sin1 * sin1).sqrt();
    let t1 = tan1 * tan1;
    let c1 = ep2 * cos1 * cos1;
    let r1 = WGS84_A * (1.0 - WGS84_E2) / (1.0 - WGS84_E2 * sin1 * sin1).powf(1.5);
    let d = x / (n1 * UTM_K0);

    let lat = phi1
        - (n1 * tan1 / r1)
            * (d * d / 2.0
                - (5.0 + 3.0 * t1 + 10.0 * c1 - 4.0 * c1 * c1 - 9.0 * ep2) * d.powi(4) / 24.0
                + (61.0 + 90.0 * t1 + 298.0 * c1 + 45.0 * t1 * t1 - 252.0 * ep2 - 3.0 * c1 * c1)
                    * d.powi(6)
                    / 720.0);
    let lon0 = (f64::from(utm.zone - 1) * 6.0 - 180.0 + 3.0).to_radians();
    let lon = lon0
        + (d - (1.0 + 2.0 * t1 + c1) * d.powi(3) / 6.0
            + (5.0 - 2.0 * c1 + 28.0 * t1 - 3.0 * c1 * c1 + 8.0 * ep2 + 24.0 * t1 * t1)
                * d.powi(5)
                / 120.0)
            / cos1;
    let lat_deg = lat.to_degrees();
    let lon_deg = lon.to_degrees();
    if !lat_deg.is_finite() || !lon_deg.is_finite() {
        return Err(OrthoError::InvalidUtmDomain { lat: lat_deg, lon: lon_deg });
    }
    Ok((lat_deg, lon_deg))
}
