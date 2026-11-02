/* Tests for web/viewport.js — the browser's forward and inverse map transform.
 *
 * Run directly:  node --test tests/viewport.test.js
 * Also run by tests/test_viewport.py so the normal unittest command covers it.
 */
"use strict";

const test = require("node:test");
const assert = require("node:assert/strict");
const vp = require("../web/viewport.js");

const SCENE = {
  angle_deg: 0,
  bounds: { min_x: 0, min_y: 0, max_x: 8000, max_y: 6000, width: 8000, height: 6000 },
  layers: {
    outline: [{ points: [[0, 0], [8000, 0], [8000, 6000], [0, 6000]] }],
    room: [
      { room_id: 1, name: "Living room", points: [[400, 400], [3600, 400], [3600, 5600], [400, 5600]] },
      { room_id: 2, name: "Kitchen", points: [[4000, 400], [7600, 400], [7600, 5600], [4000, 5600]] },
    ],
  },
};

function close(actual, expected, tolerance = 1e-6, message = "") {
  assert.ok(
    Math.abs(actual - expected) <= tolerance,
    `${message} expected ${expected}, got ${actual}`,
  );
}

test("rotate/unrotate are inverses for every supported map angle", () => {
  const samples = [[0, 0], [1234, -567], [-5000, 2500], [9000, -9000]];
  for (const angle of [0, 90, 180, 270, -90, 450]) {
    for (const [x, y] of samples) {
      const [rx, ry] = vp.rotateMapPoint(x, y, angle);
      const [ux, uy] = vp.unrotateMapPoint(rx, ry, angle);
      assert.deepEqual([ux, uy], [x, y], `angle ${angle}, point ${x},${y}`);
    }
  }
});

test("unrotate matches the handoff's documented inverse formulas", () => {
  const rx = 100;
  const ry = 40;
  assert.deepEqual(vp.unrotateMapPoint(rx, ry, 0), [rx, ry]);
  assert.deepEqual(vp.unrotateMapPoint(rx, ry, 90), [-ry, rx]);
  assert.deepEqual(vp.unrotateMapPoint(rx, ry, 180), [-rx, -ry]);
  assert.deepEqual(vp.unrotateMapPoint(rx, ry, 270), [ry, -rx]);
});

test("project then unproject round-trips CSS pixels for every map angle", () => {
  const points = [[0, 0], [2000, 3000], [5800, 3000], [7999, 5999], [123, 4567]];
  for (const angle of [0, 90, 180, 270]) {
    const scene = { ...SCENE, angle_deg: angle };
    const view = vp.fitMap(scene, 800, 600);
    assert.ok(view, `fitMap returned null for angle ${angle}`);
    for (const [x, y] of points) {
      const [sx, sy] = vp.projectPoint(view, x, y);
      const [ux, uy] = vp.unprojectPoint(view, sx, sy);
      close(ux, x, 1e-6, `angle ${angle} x:`);
      close(uy, y, 1e-6, `angle ${angle} y:`);
    }
  }
});

test("screen y is flipped relative to map y", () => {
  const view = vp.fitMap(SCENE, 800, 600);
  const [cx, cy] = vp.projectPoint(view, 4000, 3000);
  const [xBelow, yBelow] = vp.unprojectPoint(view, cx, cy + 60);
  close(xBelow, 4000, 1e-6, "x should not change when moving straight down:");
  assert.ok(yBelow < 3000, `clicking below the centre must lower map y, got ${yBelow}`);
});

test("pointInBounds includes the outline edges and rejects missing bounds", () => {
  const bounds = SCENE.bounds;
  assert.equal(vp.pointInBounds(bounds, 0, 0), true);
  assert.equal(vp.pointInBounds(bounds, 8000, 6000), true);
  assert.equal(vp.pointInBounds(bounds, 4000, 3000), true);
  assert.equal(vp.pointInBounds(bounds, -1, 3000), false);
  assert.equal(vp.pointInBounds(bounds, 4000, 6001), false);
  assert.equal(vp.pointInBounds(null, 4000, 3000), false);
});

test("roomAtPoint finds the containing room and rejects the gap", () => {
  assert.equal(vp.roomAtPoint(SCENE, 2000, 3000)?.name, "Living room");
  assert.equal(vp.roomAtPoint(SCENE, 5800, 3000)?.name, "Kitchen");
  assert.equal(vp.roomAtPoint(SCENE, 3800, 3000), null); // between the two rooms
  assert.equal(vp.roomAtPoint(SCENE, 100, 100), null);   // in bounds, outside every room
});

test("polygonArea is absolute for either winding order", () => {
  const clockwise = [[0, 0], [4000, 0], [4000, 3000], [0, 3000]];
  const counter = [[0, 3000], [4000, 3000], [4000, 0], [0, 0]];
  assert.equal(vp.polygonArea(clockwise), 12_000_000);
  assert.equal(vp.polygonArea(counter), 12_000_000);
  assert.equal(vp.polygonArea([[0, 0], [1, 0]]), 0);
  assert.equal(vp.polygonArea(null), 0);
});

test("polygon boundary counts as inside, just outside does not", () => {
  const square = [[0, 0], [1000, 0], [1000, 1000], [0, 1000]];
  assert.equal(vp.pointInPolygon(square, 500, 0), true);    // edge
  assert.equal(vp.pointInPolygon(square, 0, 0), true);      // vertex
  assert.equal(vp.pointInPolygon(square, 1000, 500), true); // right edge
  assert.equal(vp.pointInPolygon(square, 500, -1), false);
  assert.equal(vp.pointInPolygon(square, 1001, 500), false);
});

test("overlapping room polygons resolve to the smallest absolute area", () => {
  const scene = {
    angle_deg: 0,
    bounds: SCENE.bounds,
    layers: {
      room: [
        { room_id: 1, name: "Big", points: [[0, 0], [4000, 0], [4000, 4000], [0, 4000]] },
        { room_id: 2, name: "Small", points: [[1000, 1000], [2000, 1000], [2000, 2000], [1000, 2000]] },
      ],
    },
  };
  assert.equal(vp.roomAtPoint(scene, 1500, 1500)?.room_id, 2); // overlap -> smaller
  assert.equal(vp.roomAtPoint(scene, 500, 500)?.room_id, 1);   // only the big room
  // Ties keep scene order, and a shared wall on unequal rooms still resolves deterministically.
  const tied = {
    angle_deg: 0,
    bounds: SCENE.bounds,
    layers: {
      room: [
        { room_id: 3, name: "First", points: [[0, 0], [1000, 0], [1000, 1000], [0, 1000]] },
        { room_id: 4, name: "Second", points: [[0, 0], [1000, 0], [1000, 1000], [0, 1000]] },
      ],
    },
  };
  assert.equal(vp.roomAtPoint(tied, 500, 500)?.room_id, 3);
});

test("screen->map room hit testing works for every map angle", () => {
  for (const angle of [0, 90, 180, 270]) {
    const scene = { ...SCENE, angle_deg: angle };
    const view = vp.fitMap(scene, 800, 600);
    assert.ok(view, `fitMap returned null for angle ${angle}`);
    const [sx, sy] = vp.projectPoint(view, 5800, 3000);
    const [x, y] = vp.unprojectPoint(view, sx, sy);
    close(x, 5800, 1e-6, `angle ${angle} x:`);
    close(y, 3000, 1e-6, `angle ${angle} y:`);
    assert.equal(vp.roomAtPoint(scene, Math.round(x), Math.round(y))?.room_id, 2);
    const [gx, gy] = vp.unprojectPoint(view, ...vp.projectPoint(view, 3800, 3000));
    assert.equal(vp.roomAtPoint(scene, Math.round(gx), Math.round(gy)), null);
  }
});

test("fitMap falls back to bounds when the outline is missing", () => {
  const scene = { angle_deg: 0, bounds: SCENE.bounds, layers: {} };
  const view = vp.fitMap(scene, 640, 480);
  assert.ok(view);
  const [sx, sy] = vp.projectPoint(view, 0, 6000);
  assert.ok(sx >= 0 && sx <= 640 && sy >= 0 && sy <= 480);
  const [ux, uy] = vp.unprojectPoint(view, sx, sy);
  close(ux, 0);
  close(uy, 6000);
});
