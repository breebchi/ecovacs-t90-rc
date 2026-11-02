/* Viewport transform for the floorplan canvas.
 *
 * The map is vector geometry in millimetres in the same frame as getPos/mapPoint
 * (docs/map-format.md §6). Drawing needs a fit plus a y-flip; click-to-go needs the exact
 * inverse. Forward and inverse live next to each other on purpose: a sign error here sends
 * the robot into the wrong room.
 *
 * Loaded as a classic script in the browser (window.MapViewport) and require()d by
 * tests/viewport.test.js under Node, so the inverse has a test that exercises this code.
 */
(function (root, factory) {
  "use strict";
  const api = factory();
  if (typeof module === "object" && module.exports) module.exports = api;
  if (root) root.MapViewport = api;
})(typeof globalThis !== "undefined" ? globalThis : this, function () {
  "use strict";

  function normalizeAngle(angle) {
    const value = Number(angle) || 0;
    return ((value % 360) + 360) % 360;
  }

  /* Map millimetres -> rotated millimetres used by the viewport. */
  function rotateMapPoint(x, y, angle) {
    switch (normalizeAngle(angle)) {
      case 90: return [y, -x];
      case 180: return [-x, -y];
      case 270: return [-y, x];
      default: return [x, y];
    }
  }

  /* Inverse of rotateMapPoint. Keep it immediately below the forward version. */
  function unrotateMapPoint(rx, ry, angle) {
    switch (normalizeAngle(angle)) {
      case 90: return [-ry, rx];    // (rx, ry) = rotate(x, y) = (y, -x)
      case 180: return [-rx, -ry];
      case 270: return [ry, -rx];   // (rx, ry) = rotate(x, y) = (-y, x)
      default: return [rx, ry];
    }
  }

  /* Fit the rotated outline (or the bounds, if it has no outline) into a CSS-pixel box. */
  function fitMap(scene, width, height) {
    const angle = normalizeAngle(scene.angle_deg);
    const points = [];
    for (const entry of scene.layers?.outline ?? []) {
      for (const [x, y] of entry.points ?? []) points.push(rotateMapPoint(x, y, angle));
    }
    if (!points.length && scene.bounds) {
      const { min_x, min_y, max_x, max_y } = scene.bounds;
      points.push(
        rotateMapPoint(min_x, min_y, angle),
        rotateMapPoint(max_x, min_y, angle),
        rotateMapPoint(max_x, max_y, angle),
        rotateMapPoint(min_x, max_y, angle),
      );
    }
    if (!points.length) return null;
    const xs = points.map((p) => p[0]);
    const ys = points.map((p) => p[1]);
    const minX = Math.min(...xs);
    const maxX = Math.max(...xs);
    const minY = Math.min(...ys);
    const maxY = Math.max(...ys);
    const spanX = Math.max(maxX - minX, 1);
    const spanY = Math.max(maxY - minY, 1);
    const padding = 22;
    const scale = Math.min((width - 2 * padding) / spanX, (height - 2 * padding) / spanY);
    return {
      angle,
      scale,
      offsetX: (width - spanX * scale) / 2 - minX * scale,
      offsetY: (height - spanY * scale) / 2 + maxY * scale,
    };
  }

  /* Map millimetres -> canvas CSS pixels. */
  function projectPoint(view, x, y) {
    const [rx, ry] = rotateMapPoint(x, y, view.angle);
    return [view.offsetX + rx * view.scale, view.offsetY - ry * view.scale];
  }

  /* Canvas CSS pixels -> map millimetres. Exact inverse of projectPoint. */
  function unprojectPoint(view, screenX, screenY) {
    const rx = (screenX - view.offsetX) / view.scale;
    const ry = (view.offsetY - screenY) / view.scale; // undo the screen y-flip
    return unrotateMapPoint(rx, ry, view.angle);
  }

  function pointInBounds(bounds, x, y) {
    if (!bounds) return false;
    const values = [bounds.min_x, bounds.min_y, bounds.max_x, bounds.max_y];
    if (!values.every(Number.isFinite)) return false;
    return x >= bounds.min_x && x <= bounds.max_x && y >= bounds.min_y && y <= bounds.max_y;
  }

  /* Absolute polygon area in square millimetres (shoelace formula). */
  function polygonArea(points) {
    if (!Array.isArray(points) || points.length < 3) return 0;
    let sum = 0;
    for (let i = 0, j = points.length - 1; i < points.length; j = i++) {
      sum += points[j][0] * points[i][1] - points[i][0] * points[j][1];
    }
    return Math.abs(sum) / 2;
  }

  /* Exact point-on-edge test; room polygons are closed, so every edge counts. */
  function pointOnSegment(ax, ay, bx, by, x, y) {
    const cross = (bx - ax) * (y - ay) - (by - ay) * (x - ax);
    if (Math.abs(cross) > 1e-9) return false;
    return x >= Math.min(ax, bx) && x <= Math.max(ax, bx)
      && y >= Math.min(ay, by) && y <= Math.max(ay, by);
  }

  /* Ray casting; the payload room/blockline polygons are implicitly closed.
   * A point on an edge or vertex counts as inside: tapping a shared wall then has a
   * deterministic answer (the smaller room, via roomAtPoint) instead of a gap. */
  function pointInPolygon(points, x, y) {
    if (!Array.isArray(points) || points.length < 3) return false;
    let inside = false;
    for (let i = 0, j = points.length - 1; i < points.length; j = i++) {
      const [xi, yi] = points[i];
      const [xj, yj] = points[j];
      if (pointOnSegment(xj, yj, xi, yi, x, y)) return true;
      if ((yi > y) !== (yj > y) && x < ((xj - xi) * (y - yi)) / (yj - yi) + xi) inside = !inside;
    }
    return inside;
  }

  /* The room polygon containing a map point, or null.
   *
   * If polygons overlap, the smallest by absolute area wins; ties keep the first room in
   * scene order. The rule is deterministic, so a tap on an overlap or a shared wall selects
   * one predictable room instead of depending on the payload order. Used for the M3 room
   * readout and for M4 room selection. */
  function roomAtPoint(scene, x, y) {
    let best = null;
    let bestArea = Infinity;
    for (const entry of scene?.layers?.room ?? []) {
      const points = entry.points ?? [];
      if (!pointInPolygon(points, x, y)) continue;
      const area = polygonArea(points);
      if (area < bestArea) {
        best = entry;
        bestArea = area;
      }
    }
    return best;
  }

  return {
    normalizeAngle,
    rotateMapPoint,
    unrotateMapPoint,
    fitMap,
    projectPoint,
    unprojectPoint,
    pointInBounds,
    polygonArea,
    pointInPolygon,
    roomAtPoint,
  };
});
