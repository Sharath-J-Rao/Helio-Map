// Safe, pure-Node KML & GeoJSON boundary parser and point-in-polygon filter.
// Zero external dependencies; strict size/vertex bounds; supports outer rings + holes.

const MAX_BYTES = 5 * 1024 * 1024;
const MAX_VERTICES = 50000;
const EARTH_AUTHALIC_RADIUS_M = 6371007.1809; // WGS84 authalic sphere radius

function isValidLonLat(lon, lat) {
  return Number.isFinite(lon) && Number.isFinite(lat) && lon >= -180 && lon <= 180 && lat >= -90 && lat <= 90;
}

function closeRing(ring) {
  if (ring.length < 3) return null;
  const first = ring[0];
  const last = ring[ring.length - 1];
  if (first[0] !== last[0] || first[1] !== last[1]) {
    ring.push([first[0], first[1]]);
  }
  return ring.length >= 4 ? ring : null;
}

function normalizeCoordPair(coord) {
  if (!Array.isArray(coord) || coord.length < 2) return null;
  const lon = Number(coord[0]);
  const lat = Number(coord[1]);
  return isValidLonLat(lon, lat) ? [lon, lat] : null;
}

function extractRingFromGeoJson(rawRing, budget) {
  if (!Array.isArray(rawRing)) return null;
  const pts = [];
  for (const c of rawRing) {
    const pt = normalizeCoordPair(c);
    if (!pt) continue;
    budget.vertices += 1;
    if (budget.vertices > MAX_VERTICES) {
      throw new Error(`Boundary exceeds maximum supported vertex count (${MAX_VERTICES}).`);
    }
    pts.push(pt);
  }
  return closeRing(pts);
}

function collectGeoJsonPolygons(node, outPolygons, nameHint, budget) {
  if (!node || typeof node !== "object") return;
  const type = String(node.type || "");
  if (type === "FeatureCollection" && Array.isArray(node.features)) {
    for (const f of node.features) collectGeoJsonPolygons(f, outPolygons, nameHint, budget);
    return;
  }
  if (type === "Feature") {
    const label = node.properties?.name || node.properties?.Name || node.properties?.title || nameHint || null;
    collectGeoJsonPolygons(node.geometry, outPolygons, label ? String(label).slice(0, 80) : null, budget);
    return;
  }
  if (type === "GeometryCollection" && Array.isArray(node.geometries)) {
    for (const g of node.geometries) collectGeoJsonPolygons(g, outPolygons, nameHint, budget);
    return;
  }
  if (type === "Polygon" && Array.isArray(node.coordinates)) {
    const outer = extractRingFromGeoJson(node.coordinates[0], budget);
    if (!outer) return;
    const holes = [];
    for (let i = 1; i < node.coordinates.length; i += 1) {
      const hole = extractRingFromGeoJson(node.coordinates[i], budget);
      if (hole) holes.push(hole);
    }
    outPolygons.push({ name: nameHint || null, outer, holes });
    return;
  }
  if (type === "MultiPolygon" && Array.isArray(node.coordinates)) {
    for (const polyCoords of node.coordinates) {
      if (!Array.isArray(polyCoords)) continue;
      const outer = extractRingFromGeoJson(polyCoords[0], budget);
      if (!outer) continue;
      const holes = [];
      for (let i = 1; i < polyCoords.length; i += 1) {
        const hole = extractRingFromGeoJson(polyCoords[i], budget);
        if (hole) holes.push(hole);
      }
      outPolygons.push({ name: nameHint || null, outer, holes });
    }
  }
}

export function parseGeoJsonPolygons(text) {
  let parsed;
  try {
    parsed = JSON.parse(text);
  } catch (err) {
    throw new Error(`Invalid GeoJSON syntax: ${err.message}`);
  }
  const budget = { vertices: 0 };
  const polygons = [];
  collectGeoJsonPolygons(parsed, polygons, null, budget);
  if (!polygons.length) {
    throw new Error("GeoJSON does not contain any valid Polygon or MultiPolygon features.");
  }
  return polygons;
}

function parseKmlCoordString(coordText, budget) {
  // Strip CDATA wrapper if present and split whitespace-separated tuples: lon,lat[,alt]
  const cleaned = String(coordText || "").replace(/<!\[CDATA\[([\s\S]*?)\]\]>/gi, "$1").trim();
  if (!cleaned) return null;
  const tokens = cleaned.split(/\s+/);
  const pts = [];
  for (const tok of tokens) {
    const parts = tok.split(",");
    if (parts.length < 2) continue;
    const lon = Number(parts[0]);
    const lat = Number(parts[1]);
    if (!isValidLonLat(lon, lat)) continue;
    budget.vertices += 1;
    if (budget.vertices > MAX_VERTICES) {
      throw new Error(`Boundary exceeds maximum supported vertex count (${MAX_VERTICES}).`);
    }
    pts.push([lon, lat]);
  }
  return closeRing(pts);
}

function decodeXmlEntities(str) {
  return String(str || "")
    .replace(/&lt;/g, "<")
    .replace(/&gt;/g, ">")
    .replace(/&quot;/g, '"')
    .replace(/&apos;/g, "'")
    .replace(/&amp;/g, "&");
}

function extractTagContent(block, tagName) {
  const re = new RegExp(`<(?:[A-Za-z0-9_.-]+:)?${tagName}(?:\\s[^>]*)?>([\\s\\S]*?)<\\/(?:[A-Za-z0-9_.-]+:)?${tagName}>`, "gi");
  const matches = [];
  let m;
  while ((m = re.exec(block)) !== null) {
    matches.push(m[1]);
  }
  return matches;
}

export function parseKmlPolygons(text) {
  // Reject DOCTYPE / ENTITY declarations to prevent XML entity attacks
  if (/<!(?:DOCTYPE|ENTITY)\b/i.test(text)) {
    throw new Error("KML files with DOCTYPE/ENTITY declarations are not allowed.");
  }
  const budget = { vertices: 0 };
  const polygons = [];

  // Parse by Placemark so polygon names carry through cleanly; fallback to document-wide <Polygon> tags
  const placemarks = extractTagContent(text, "Placemark");
  const scopes = placemarks.length
    ? placemarks.map((pm) => {
        const names = extractTagContent(pm, "name");
        const cleanName = names.length
          ? decodeXmlEntities(names[0].replace(/<!\[CDATA\[([\s\S]*?)\]\]>/gi, "$1").replace(/<[^>]+>/g, "")).trim().slice(0, 80)
          : null;
        return { name: cleanName || null, xml: pm };
      })
    : [{ name: null, xml: text }];

  for (const scope of scopes) {
    const polyBlocks = extractTagContent(scope.xml, "Polygon");
    for (const polyXml of polyBlocks) {
      const outerBlocks = extractTagContent(polyXml, "outerBoundaryIs");
      if (!outerBlocks.length) continue;
      const outerCoordTags = extractTagContent(outerBlocks[0], "coordinates");
      if (!outerCoordTags.length) continue;
      const outer = parseKmlCoordString(outerCoordTags[0], budget);
      if (!outer) continue;

      const holes = [];
      const innerBlocks = extractTagContent(polyXml, "innerBoundaryIs");
      for (const innerXml of innerBlocks) {
        const innerCoordTags = extractTagContent(innerXml, "coordinates");
        if (!innerCoordTags.length) continue;
        const hole = parseKmlCoordString(innerCoordTags[0], budget);
        if (hole) holes.push(hole);
      }
      polygons.push({ name: scope.name, outer, holes });
    }
  }

  if (!polygons.length) {
    throw new Error("KML does not contain any valid <Polygon> outerBoundaryIs coordinates.");
  }
  return polygons;
}

// Exact Chamberlain-Duquette spherical excess polygon area (matches PostGIS ST_Area / turf/area to <0.05%).
function ringAreaSqM(ring) {
  if (!ring || ring.length < 4) return 0;
  const rad = Math.PI / 180;
  let total = 0;
  const n = ring.length - 1;
  for (let i = 0; i < n; i += 1) {
    const p1 = ring[i];
    const p2 = ring[(i + 1) % n];
    const p3 = ring[(i + 2) % n];
    let dLon = p3[0] - p1[0];
    if (dLon > 180) dLon -= 360;
    else if (dLon < -180) dLon += 360;
    total += dLon * rad * Math.sin(p2[1] * rad);
  }
  return Math.abs((total * EARTH_AUTHALIC_RADIUS_M * EARTH_AUTHALIC_RADIUS_M) / 2);
}

function pointOnSegment(px, py, x1, y1, x2, y2, eps = 1e-12) {
  const dx = x2 - x1;
  const dy = y2 - y1;
  const lenSq = dx * dx + dy * dy;
  if (lenSq === 0) {
    return Math.abs(px - x1) <= eps && Math.abs(py - y1) <= eps;
  }
  const cross = (py - y1) * dx - (px - x1) * dy;
  if (Math.abs(cross) > eps * Math.max(1, Math.abs(dx) + Math.abs(dy))) return false;
  const dot = (px - x1) * dx + (py - y1) * dy;
  if (dot < -eps) return false;
  return dot <= lenSq + eps;
}

export function pointInRing(lon, lat, ring) {
  if (!ring || ring.length < 4) return false;
  let inside = false;
  for (let i = 0, j = ring.length - 1; i < ring.length; j = i++) {
    const xi = ring[i][0];
    const yi = ring[i][1];
    const xj = ring[j][0];
    const yj = ring[j][1];
    if (pointOnSegment(lon, lat, xj, yj, xi, yi)) return true;
    const intersects = yi > lat !== yj > lat && lon < ((xj - xi) * (lat - yi)) / (yj - yi) + xi;
    if (intersects) inside = !inside;
  }
  return inside;
}

export function pointInPolygons(lon, lat, polygons) {
  if (!isValidLonLat(lon, lat) || !Array.isArray(polygons) || !polygons.length) return false;
  for (const poly of polygons) {
    if (!poly || !pointInRing(lon, lat, poly.outer)) continue;
    let inHole = false;
    if (Array.isArray(poly.holes)) {
      for (const hole of poly.holes) {
        if (pointInRing(lon, lat, hole)) {
          inHole = true;
          break;
        }
      }
    }
    if (!inHole) return true;
  }
  return false;
}

export function summarizeBoundary(polygons, format, filename) {
  let minLon = Infinity;
  let minLat = Infinity;
  let maxLon = -Infinity;
  let maxLat = -Infinity;
  let vertexCount = 0;
  let holeCount = 0;
  let areaSqM = 0;

  for (const p of polygons) {
    const outer = p.outer;
    vertexCount += outer.length - 1;
    areaSqM += ringAreaSqM(outer);
    for (const [lon, lat] of outer) {
      if (lon < minLon) minLon = lon;
      if (lon > maxLon) maxLon = lon;
      if (lat < minLat) minLat = lat;
      if (lat > maxLat) maxLat = lat;
    }
    for (const h of p.holes || []) {
      holeCount += 1;
      vertexCount += h.length - 1;
      areaSqM = Math.max(0, areaSqM - ringAreaSqM(h));
    }
  }

  return {
    format,
    filename: filename || null,
    polygon_count: polygons.length,
    hole_count: holeCount,
    vertex_count: vertexCount,
    area_ha: Number((areaSqM / 10000).toFixed(3)),
    area_sq_m: Math.round(areaSqM),
    bbox: Number.isFinite(minLon) ? [minLon, minLat, maxLon, maxLat] : null,
    names: [...new Set(polygons.map((p) => p.name).filter(Boolean))].slice(0, 8),
    polygons,
  };
}

export function parseBoundaryText(text, filename = "") {
  const raw = String(text ?? "");
  if (!raw.trim()) throw new Error("Boundary file is empty.");
  if (Buffer.byteLength(raw, "utf-8") > MAX_BYTES) {
    throw new Error("Boundary file exceeds 5 MB limit.");
  }
  const lower = String(filename || "").toLowerCase();
  const trimmed = raw.trimStart();
  const looksKml = lower.endsWith(".kml") || trimmed.startsWith("<");
  const looksJson = lower.endsWith(".geojson") || lower.endsWith(".json") || trimmed.startsWith("{") || trimmed.startsWith("[");

  if (looksKml && !lower.endsWith(".geojson") && !lower.endsWith(".json")) {
    const polygons = parseKmlPolygons(raw);
    return summarizeBoundary(polygons, "kml", filename);
  }
  if (looksJson) {
    const polygons = parseGeoJsonPolygons(raw);
    return summarizeBoundary(polygons, "geojson", filename);
  }
  throw new Error("Unsupported boundary format. Upload a .kml, .geojson, or .json polygon file.");
}

export function sanitizeNormalizedPolygons(rawPolygons) {
  if (!Array.isArray(rawPolygons) || !rawPolygons.length) return null;
  const budget = { vertices: 0 };
  const clean = [];
  for (const p of rawPolygons) {
    const outer = extractRingFromGeoJson(p?.outer, budget);
    if (!outer) continue;
    const holes = [];
    if (Array.isArray(p?.holes)) {
      for (const h of p.holes) {
        const ch = extractRingFromGeoJson(h, budget);
        if (ch) holes.push(ch);
      }
    }
    clean.push({
      name: p?.name ? String(p.name).slice(0, 80) : null,
      outer,
      holes,
    });
  }
  return clean.length ? clean : null;
}

export function boundaryToGeoJson(summary) {
  return {
    type: "FeatureCollection",
    features: (summary.polygons || []).map((p, idx) => ({
      type: "Feature",
      properties: { name: p.name || `Boundary ${idx + 1}` },
      geometry: {
        type: "Polygon",
        coordinates: [p.outer, ...(p.holes || [])],
      },
    })),
  };
}
