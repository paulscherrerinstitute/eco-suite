// jfview geometry: detector pixels -> outgoing direction, angles, q, h k l.
//
// The same model as eco.detector.jungfrau_live.pixel_coordinates (checked
// against it in tests/test_jfview.py, with node): the matrices come from
// hklforge on the eco side, per diffractometer position:
//   D  detector arm rotation (lab), S  sample rotation (lab <- phi frame),
//   k  |k| (2 pi / lambda), beam  incoming direction (lab), UB  (phi frame).
// A pixel's vector at detector circles 0 is
//   v = distance * n + (col - cx) * pix * fast + (row - cy) * pix * slow,
// n = fast x slow turned towards the beam; kout = D v / |D v|,
// q_lab = k (kout - beam), q_phi = S^T q_lab, hkl = UB^-1 q_phi.
// Angles: 2theta = acos(kout . beam); azimuth = atan2(kout_x, kout_y)
// (0 up, 90 towards lab x+); gamma/delta of a pixel are the detector circles
// that would point the arm at it: gamma = atan2(x, z), delta = asin(y).
(function (root) {
  "use strict";
  const R2D = 180 / Math.PI;

  function cross(a, b) {
    return [a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0]];
  }
  function dot(a, b) { return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]; }
  function norm(a) { return Math.hypot(a[0], a[1], a[2]); }
  function unit(a) { const n = norm(a); return [a[0] / n, a[1] / n, a[2] / n]; }
  function mv(M, v) { return [dot(M[0], v), dot(M[1], v), dot(M[2], v)]; }
  function mtv(M, v) {
    return [M[0][0] * v[0] + M[1][0] * v[1] + M[2][0] * v[2],
            M[0][1] * v[0] + M[1][1] * v[1] + M[2][1] * v[2],
            M[0][2] * v[0] + M[1][2] * v[1] + M[2][2] * v[2]];
  }
  function inv3(M) {
    const [a, b, c] = M[0], [d, e, f] = M[1], [g, h, i] = M[2];
    const A = e * i - f * h, B = -(d * i - f * g), C = d * h - e * g;
    const det = a * A + b * B + c * C;
    if (!det) return null;
    return [[A / det, -(b * i - c * h) / det, (b * f - c * e) / det],
            [B / det, (a * i - c * g) / det, -(a * f - c * d) / det],
            [C / det, -(a * h - b * g) / det, (a * e - b * d) / det]];
  }
  function matmul(A, B) {
    const out = [[0, 0, 0], [0, 0, 0], [0, 0, 0]];
    for (let r = 0; r < 3; r++) for (let c = 0; c < 3; c++)
      out[r][c] = A[r][0] * B[0][c] + A[r][1] * B[1][c] + A[r][2] * B[2][c];
    return out;
  }

  function faceNormal(geom) {
    let n = cross(geom.fast_axis, geom.slow_axis);
    if (n[2] < 0) n = [-n[0], -n[1], -n[2]];
    return unit(n);
  }

  // one pixel (full-resolution col, row) -> everything, for hover readouts
  function pixel(pos, geom, col, row) {
    const n = faceNormal(geom), f = geom.fast_axis, s = geom.slow_axis, p = geom.pixel_size;
    const dc = (col - geom.center[0]) * p, dr = (row - geom.center[1]) * p;
    const v = [geom.distance * n[0] + dc * f[0] + dr * s[0],
               geom.distance * n[1] + dc * f[1] + dr * s[1],
               geom.distance * n[2] + dc * f[2] + dr * s[2]];
    const ko = unit(mv(pos.D, v));
    const b = pos.beam || [0, 0, 1];
    const ql = [pos.k * (ko[0] - b[0]), pos.k * (ko[1] - b[1]), pos.k * (ko[2] - b[2])];
    const qp = mtv(pos.S, ql);
    const out = {
      kout: ko, q_lab: ql, q_phi: qp, q: norm(ql),
      tth: Math.acos(Math.max(-1, Math.min(1, dot(ko, b)))) * R2D,
      azimuth: Math.atan2(ko[0], ko[1]) * R2D,
      gamma: Math.atan2(ko[0], ko[2]) * R2D,
      delta: Math.asin(Math.max(-1, Math.min(1, ko[1]))) * R2D,
    };
    if (pos.UB) out.hkl = mv(inv3(pos.UB), qp);
    return out;
  }

  // all pixels of a binned (h, w) image, bin b: typed arrays for the views
  function grid(pos, geom, h, w, b) {
    const N = h * w;
    const n = faceNormal(geom), f = geom.fast_axis, s = geom.slow_axis, p = geom.pixel_size;
    const D = pos.D, S = pos.S, k = pos.k, bm = pos.beam || [0, 0, 1];
    const UBi = pos.UB ? inv3(pos.UB) : null;
    const qphi = new Float32Array(3 * N), hkl = UBi ? new Float32Array(3 * N) : null;
    const tth = new Float32Array(N), az = new Float32Array(N), gam = new Float32Array(N),
          del = new Float32Array(N), q = new Float32Array(N);
    const off = (b - 1) / 2;
    for (let r = 0; r < h; r++) {
      const dr = (r * b + off - geom.center[1]) * p;
      for (let c = 0; c < w; c++) {
        const dc = (c * b + off - geom.center[0]) * p;
        const vx = geom.distance * n[0] + dc * f[0] + dr * s[0];
        const vy = geom.distance * n[1] + dc * f[1] + dr * s[1];
        const vz = geom.distance * n[2] + dc * f[2] + dr * s[2];
        let kx = D[0][0] * vx + D[0][1] * vy + D[0][2] * vz;
        let ky = D[1][0] * vx + D[1][1] * vy + D[1][2] * vz;
        let kz = D[2][0] * vx + D[2][1] * vy + D[2][2] * vz;
        const L = Math.hypot(kx, ky, kz); kx /= L; ky /= L; kz /= L;
        const i = r * w + c;
        const qx = k * (kx - bm[0]), qy = k * (ky - bm[1]), qz = k * (kz - bm[2]);
        const px = S[0][0] * qx + S[1][0] * qy + S[2][0] * qz;
        const py = S[0][1] * qx + S[1][1] * qy + S[2][1] * qz;
        const pz = S[0][2] * qx + S[1][2] * qy + S[2][2] * qz;
        qphi[3 * i] = px; qphi[3 * i + 1] = py; qphi[3 * i + 2] = pz;
        if (UBi) {
          hkl[3 * i] = UBi[0][0] * px + UBi[0][1] * py + UBi[0][2] * pz;
          hkl[3 * i + 1] = UBi[1][0] * px + UBi[1][1] * py + UBi[1][2] * pz;
          hkl[3 * i + 2] = UBi[2][0] * px + UBi[2][1] * py + UBi[2][2] * pz;
        }
        const cb = kx * bm[0] + ky * bm[1] + kz * bm[2];
        tth[i] = Math.acos(cb > 1 ? 1 : cb < -1 ? -1 : cb) * R2D;
        az[i] = Math.atan2(kx, ky) * R2D;
        gam[i] = Math.atan2(kx, kz) * R2D;
        del[i] = Math.asin(ky > 1 ? 1 : ky < -1 ? -1 : ky) * R2D;
        q[i] = Math.hypot(qx, qy, qz);
      }
    }
    return { qphi, hkl, tth, az, gam, del, q, h, w, b };
  }

  // the Ewald sphere of a position in the phi frame: centre S^T(-k beam), radius k
  function ewald(pos) {
    const b = pos.beam || [0, 0, 1];
    return { centre: mtv(pos.S, [-pos.k * b[0], -pos.k * b[1], -pos.k * b[2]]), radius: pos.k };
  }

  // plane in index space: x = c0 * w + a u + b v; coefficients (a, b, c) of a point
  function planeBasis(u, v, w) {
    const M = [[u[0], v[0], w[0]], [u[1], v[1], w[1]], [u[2], v[2], w[2]]];
    return { M, Mi: inv3(M) };
  }

  const api = { cross, dot, norm, unit, mv, mtv, inv3, matmul, faceNormal, pixel, grid, ewald, planeBasis };
  if (typeof module !== "undefined" && module.exports) module.exports = api;
  else root.JFGeom = api;
})(typeof window !== "undefined" ? window : this);
