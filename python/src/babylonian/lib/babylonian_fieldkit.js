/*
 * Babylonian field kit: animated scalar-field surfaces for the shared Babylonian runtime.
 *
 * Loaded before inst/htmlwidgets/babylon.js (an HTMLWidgets dependency in R, prepended to the
 * widget source in Python). It defines window.BabylonianFieldKit; babylon.js creates one kit per
 * widget and hands it the scene, the camera and a few registration hooks.
 *
 * What it adds to the scene spec (see shared/babylonian_scene.schema.json):
 *
 *   scene.geometries   named per-phase vertex arrays, shared by any number of primitives:
 *                        { name: { phases: [xyz per phase] } }
 *                        { name: { embed: { layers: [a, b], index, weight, t } } }   vertices that ride
 *                          inside two animated layers (bilinear corners in each, blended by t)
 *   scene.playback     one clock: { n_phases, fps, phase, autoplay, loop, marks, transport }
 *   scene.camera       { fov_deg, target, distance, presets: { name: { direction, up } }, preset, tween_ms }
 *   scene.views        several viewports of one scene: [{ name, label, clock: "live" | { phase } }]
 *   scene.layout       { views: [names shown], gap_px }
 *   scene.render       { device_pixel_ratio, tone_mapping: "aces" | "none", exposure, light_rig }
 *
 *   primitive animated_surface3d   a surface that moves through the phases, optionally refined
 *                                   (Catmull-Rom on a structured grid), painted with a field
 *                                   material or a surface material, with wide lines riding on it
 *   primitive wide_lines3d          static screen-space lines of a set pixel width
 *
 * Materials (primitive.material.type):
 *   field     per-fragment lookup into a 256-texel ramp, fwidth contour lines, dim / clip
 *             channels, key + fill + specular + Fresnel rim lighting (or none)
 *   surface   a translucent or opaque colour, unlit ("basic") or physically lit ("standard",
 *             three.js MeshStandardMaterial maths) by scene.render.light_rig, with ACES tone
 *             mapping and sRGB output like a default three.js / react-three-fiber canvas
 *
 * Nothing here knows about hearts: the grid, the layers and the clock are generic.
 */
(function (root) {
  "use strict";

  if (root.BabylonianFieldKit) {
    return;
  }

  var MAX_EDGES = 12;
  var MAX_DIR_LIGHTS = 4;

  // ---------------------------------------------------------------------------
  // Data decoding: plain arrays, typed arrays, or { dtype, b64 } blobs
  // ---------------------------------------------------------------------------

  function decodeBase64(b64) {
    var bin = root.atob(b64);
    var bytes = new Uint8Array(bin.length);
    for (var i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);
    return bytes.buffer;
  }

  function isBlob(x) {
    return x && typeof x === "object" && typeof x.b64 === "string";
  }

  function toF32(x) {
    if (x == null) return null;
    if (x instanceof Float32Array) return x;
    if (isBlob(x)) {
      var buf = decodeBase64(x.b64);
      var dtype = x.dtype || "f32";
      if (dtype === "f32") return new Float32Array(buf);
      if (dtype === "f64") return Float32Array.from(new Float64Array(buf));
      if (dtype === "u32") return Float32Array.from(new Uint32Array(buf));
      if (dtype === "i32") return Float32Array.from(new Int32Array(buf));
      throw new Error("fieldkit: unsupported dtype " + dtype);
    }
    if (Array.isArray(x)) {
      var out = new Float32Array(x.length);
      for (var i = 0; i < x.length; i++) {
        var v = x[i];
        out[i] = v == null || !isFinite(v) ? NaN : v;
      }
      return out;
    }
    if (ArrayBuffer.isView(x)) return Float32Array.from(x);
    throw new Error("fieldkit: cannot read numeric array");
  }

  function toU32(x) {
    if (x == null) return null;
    if (x instanceof Uint32Array) return x;
    if (isBlob(x)) {
      var buf = decodeBase64(x.b64);
      var dtype = x.dtype || "u32";
      if (dtype === "u32") return new Uint32Array(buf);
      if (dtype === "i32") return Uint32Array.from(new Int32Array(buf));
      if (dtype === "u16") return Uint32Array.from(new Uint16Array(buf));
      return Uint32Array.from(toF32(x));
    }
    if (Array.isArray(x)) {
      var flat = [];
      for (var i = 0; i < x.length; i++) {
        if (Array.isArray(x[i])) {
          for (var j = 0; j < x[i].length; j++) flat.push(x[i][j]);
        } else {
          flat.push(x[i]);
        }
      }
      return Uint32Array.from(flat);
    }
    return Uint32Array.from(x);
  }

  // A per-phase list (array of arrays / blobs), or a single array used for every phase
  function toPhaseList(x) {
    if (x == null) return null;
    if (Array.isArray(x) && x.length && (Array.isArray(x[0]) || isBlob(x[0]) || ArrayBuffer.isView(x[0]))) {
      return x.map(toF32);
    }
    return [toF32(x)];
  }

  // ---------------------------------------------------------------------------
  // Colour
  // ---------------------------------------------------------------------------

  function parseColor(value, fallback) {
    if (Array.isArray(value) && value.length >= 3) {
      var mx = Math.max(value[0], value[1], value[2]);
      var s = mx > 1 ? 1 / 255 : 1;
      return [value[0] * s, value[1] * s, value[2] * s];
    }
    if (typeof value !== "string") return fallback || [1, 1, 1];
    var v = value.trim();
    if (v[0] === "#") {
      if (v.length === 4) {
        return [1, 2, 3].map(function (i) { return parseInt(v[i] + v[i], 16) / 255; });
      }
      if (v.length >= 7) {
        return [1, 3, 5].map(function (i) { return parseInt(v.slice(i, i + 2), 16) / 255; });
      }
    }
    var m = v.match(/rgba?\(([^)]+)\)/i);
    if (m) {
      var parts = m[1].split(",").map(function (p) { return parseFloat(p); });
      return [parts[0] / 255, parts[1] / 255, parts[2] / 255];
    }
    return fallback || [1, 1, 1];
  }

  function srgbToLinear(c) {
    return c.map(function (x) {
      return x <= 0.04045 ? x / 12.92 : Math.pow((x + 0.055) / 1.055, 2.4);
    });
  }

  function toHex(rgb255) {
    return "#" + rgb255.map(function (v) {
      return Math.max(0, Math.min(255, Math.round(v))).toString(16).padStart(2, "0");
    }).join("");
  }

  function hex255(c) {
    return parseColor(c).map(function (x) { return x * 255; });
  }

  // ---------------------------------------------------------------------------
  // Ramps: colour stops, hard bands, soft bands (smoothstep zones at each band edge)
  // ---------------------------------------------------------------------------

  function bandTo(b) {
    return b.to == null ? Infinity : Number(b.to);
  }

  function bandIndex(bands, value) {
    for (var i = 0; i < bands.length; i++) if (value < bandTo(bands[i])) return i;
    return bands.length - 1;
  }

  /** Hard bands: n evenly spaced stops, each the colour of the band its value falls in. */
  function bandRamp(bands, limits, n) {
    n = n || 64;
    var out = [];
    for (var i = 0; i < n; i++) {
      var value = limits[0] + ((i + 0.5) / n) * (limits[1] - limits[0]);
      out.push(bands[bandIndex(bands, value)].color);
    }
    return out;
  }

  /** Soft bands: each band flat, blending into its neighbour across a zone `blend` wide at each edge. */
  function softBandRamp(bands, limits, blend, n) {
    n = n || 256;
    var out = [];
    for (var i = 0; i < n; i++) {
      var value = limits[0] + ((i + 0.5) / n) * (limits[1] - limits[0]);
      var b = 0;
      for (var k = 0; k < bands.length; k++) {
        if (value < bandTo(bands[k])) { b = k; break; }
      }
      var here = hex255(bands[b].color);
      var lo = b > 0 ? bandTo(bands[b - 1]) : -Infinity;
      var hi = bandTo(bands[b]);
      var edge, other;
      if (value - lo < hi - value) { edge = lo; other = bands[b - 1]; } else { edge = hi; other = bands[b + 1]; }
      if (!other || !isFinite(edge) || Math.abs(value - edge) > blend / 2) {
        out.push(toHex(here));
        continue;
      }
      var s = (value - edge) / blend + 0.5;
      var t = s * s * (3 - 2 * s);
      var otherRgb = hex255(other.color);
      var lowSide = value < edge ? here : otherRgb;
      var highSide = value < edge ? otherRgb : here;
      out.push(toHex(lowSide.map(function (v, j) { return v + (highSide[j] - v) * t; })));
    }
    return out;
  }

  function bandEdges(bands, limits) {
    return bands.map(bandTo).filter(function (v) {
      return isFinite(v) && v > limits[0] && v < limits[1];
    });
  }

  /**
   * A ramp spec → evenly spaced CSS colour stops.
   *   ["#a", "#b", ...]                                   even stops
   *   { colors: [...] }                                  even stops
   *   { stops: [[t, color], ...] }                        arbitrary positions (resampled to 256)
   *   { bands: [{ to, color }], soft: blend, n }          hard (soft = 0) or soft bands over `limits`
   */
  function rampColors(spec, limits) {
    if (!spec) return ["#3b4cc0", "#f7f7f7", "#b40426"];
    if (Array.isArray(spec)) return spec;
    if (spec.colors) return spec.colors;
    if (spec.bands) {
      var lim = spec.limits || limits;
      return spec.soft ? softBandRamp(spec.bands, lim, spec.soft, spec.n || 256) : bandRamp(spec.bands, lim, spec.n || 160);
    }
    if (spec.stops) {
      var stops = spec.stops.map(function (s) { return [Number(s[0]), parseColor(s[1])]; })
        .sort(function (a, b) { return a[0] - b[0]; });
      var out = [];
      for (var i = 0; i < 256; i++) {
        var t = i / 255;
        var k = 0;
        while (k < stops.length - 2 && t > stops[k + 1][0]) k++;
        var a = stops[k], b = stops[Math.min(k + 1, stops.length - 1)];
        var f = b[0] > a[0] ? Math.max(0, Math.min(1, (t - a[0]) / (b[0] - a[0]))) : 0;
        out.push(toHex(a[1].map(function (v, j) { return (v + (b[1][j] - v) * f) * 255; })));
      }
      return out;
    }
    return ["#3b4cc0", "#f7f7f7", "#b40426"];
  }

  /** Contour values: an explicit list, or "band_edges" from the ramp's bands. */
  function contourValues(spec, rampSpec, limits) {
    if (!spec) return [];
    if (spec === "band_edges" || spec === "bands") {
      return rampSpec && rampSpec.bands ? bandEdges(rampSpec.bands, rampSpec.limits || limits) : [];
    }
    if (Array.isArray(spec)) return spec.map(Number).filter(isFinite);
    if (spec.values) return spec.values.map(Number).filter(isFinite);
    return [];
  }

  /** The 256 × 1 ramp, drawn like three.js's CanvasTexture gradient (sRGB bytes, sampled raw). */
  function makeRampCanvas(colors) {
    var canvas = document.createElement("canvas");
    canvas.width = 256;
    canvas.height = 1;
    var ctx = canvas.getContext("2d");
    var gradient = ctx.createLinearGradient(0, 0, 256, 0);
    for (var i = 0; i < colors.length; i++) {
      gradient.addColorStop(colors.length > 1 ? i / (colors.length - 1) : 0, colors[i]);
    }
    ctx.fillStyle = gradient;
    ctx.fillRect(0, 0, 256, 1);
    return canvas;
  }

  function makeRampTexture(BABYLON, scene, colors, name) {
    var canvas = makeRampCanvas(colors);
    var data = canvas.getContext("2d").getImageData(0, 0, 256, 1).data;
    var tex = new BABYLON.RawTexture(
      new Uint8Array(data.buffer.slice(0)), 256, 1,
      BABYLON.Constants.TEXTUREFORMAT_RGBA, scene, false, false,
      BABYLON.Texture.BILINEAR_SAMPLINGMODE, BABYLON.Constants.TEXTURETYPE_UNSIGNED_BYTE
    );
    tex.name = name || "fieldkit-ramp";
    tex.wrapU = BABYLON.Texture.CLAMP_ADDRESSMODE;
    tex.wrapV = BABYLON.Texture.CLAMP_ADDRESSMODE;
    tex.gammaSpace = true;
    return tex;
  }

  // ---------------------------------------------------------------------------
  // Structured-grid refinement (interpolating Catmull-Rom), apex cap, two-layer shell
  // ---------------------------------------------------------------------------

  function catmullRom(t) {
    var t2 = t * t, t3 = t2 * t;
    return [(-t3 + 2 * t2 - t) / 2, (3 * t3 - 5 * t2 + 2) / 2, (-3 * t3 + 4 * t2 + t) / 2, (t3 - t2) / 2];
  }

  var refinementCache = {};

  /**
   * Per refined vertex: 16 coarse vertices and weights. Rows are clamped at both ends, columns are
   * periodic when wrap is true (clamped otherwise). S = subdivisions per coarse interval.
   * With cap, one extra vertex (index n) closes the last row with a fan.
   */
  function refinement(rows, cols, S, wrap, cap) {
    var key = [rows, cols, S, wrap ? 1 : 0, cap ? 1 : 0].join("x");
    if (refinementCache[key]) return refinementCache[key];
    var R = (rows - 1) * S + 1;
    var C = wrap ? cols * S : (cols - 1) * S + 1;
    var n = R * C;
    var idx = new Uint32Array(n * 16), w = new Float32Array(n * 16);
    function clampRow(x) { return Math.max(0, Math.min(rows - 1, x)); }
    function colIndex(x) { return wrap ? ((x % cols) + cols) % cols : Math.max(0, Math.min(cols - 1, x)); }
    for (var r = 0; r < R; r++) {
      var r0 = Math.min(Math.floor(r / S), rows - 2), tr = r / S - r0;
      var wr = catmullRom(tr), rr = [r0 - 1, r0, r0 + 1, r0 + 2].map(clampRow);
      for (var c = 0; c < C; c++) {
        var c0 = wrap ? Math.floor(c / S) : Math.min(Math.floor(c / S), cols - 2), tc = c / S - c0;
        var wc = catmullRom(tc), cc = [c0 - 1, c0, c0 + 1, c0 + 2].map(colIndex);
        var k = (r * C + c) * 16;
        for (var i = 0; i < 4; i++) {
          for (var j = 0; j < 4; j++) {
            idx[k + 4 * i + j] = rr[i] * cols + cc[j];
            w[k + 4 * i + j] = wr[i] * wc[j];
          }
        }
      }
    }
    var tris = [];
    var cSpan = wrap ? C : C - 1;
    for (r = 0; r < R - 1; r++) {
      for (c = 0; c < cSpan; c++) {
        var a = r * C + c, b = r * C + (c + 1) % C, d = (r + 1) * C + c, e = (r + 1) * C + (c + 1) % C;
        tris.push(a, d, b, b, d, e);
      }
    }
    if (cap) {
      for (c = 0; c < cSpan; c++) tris.push((R - 1) * C + c, n, (R - 1) * C + (c + 1) % C);
    }
    // the ORIGINAL grid's lines, along refined vertices
    var lines = [];
    for (r = 0; r < R; r += S) {
      for (c = 0; c < cSpan; c++) lines.push(r * C + c, r * C + (c + 1) % C);
    }
    for (c = 0; c < C; c += S) {
      for (r = 0; r < R - 1; r++) lines.push(r * C + c, (r + 1) * C + c);
    }
    var out = {
      rows: R, cols: C, n: n, size: n + (cap ? 1 : 0), cap: !!cap, S: S, coarseCols: cols, wrap: !!wrap,
      idx: idx, w: w, tris: new Uint32Array(tris), lines: new Uint32Array(lines)
    };
    refinementCache[key] = out;
    return out;
  }

  /** Refine coarse (stride floats per vertex; comps = [[src, dst]]) into out; the cap vertex = mean of the last row. */
  function refine(ref, coarse, stride, comps, out, clampToSamples) {
    var n = ref.n, idx = ref.idx, w = ref.w, k = comps.length;
    for (var v = 0; v < n; v++) {
      var base = v * 16;
      for (var q = 0; q < k; q++) {
        var src = comps[q][0], dst = comps[q][1];
        var s = 0, lo = Infinity, hi = -Infinity;
        for (var m = 0; m < 16; m++) {
          var x = coarse[idx[base + m] * stride + src];
          var wm = w[base + m];
          s += wm * x;
          if (clampToSamples && wm !== 0) {
            if (x < lo) lo = x;
            if (x > hi) hi = x;
          }
        }
        out[v * k + dst] = clampToSamples ? Math.min(hi, Math.max(lo, s)) : s;
      }
    }
    if (ref.cap) {
      for (var d = 0; d < k; d++) {
        var sum = 0;
        for (var c = 0; c < ref.cols; c++) sum += out[((ref.rows - 1) * ref.cols + c) * k + d];
        out[n * k + d] = sum / ref.cols;
      }
    }
  }

  /** Lift the cap's centre along the last rows' direction by `dome` × the ring radius (a shallow dome). */
  function domeCap(ref, p, dome) {
    if (!ref.cap || !dome) return;
    var rows = ref.rows, cols = ref.cols, n = ref.n, S = ref.S;
    function mean(r) {
      var c3 = [0, 0, 0];
      for (var k = 0; k < cols; k++) for (var a = 0; a < 3; a++) c3[a] += p[3 * (r * cols + k) + a] / cols;
      return c3;
    }
    var last = mean(rows - 1), prev = mean(Math.max(0, rows - 1 - S));
    var dir = [last[0] - prev[0], last[1] - prev[1], last[2] - prev[2]];
    var len = Math.hypot(dir[0], dir[1], dir[2]) || 1;
    var radius = 0;
    for (var k = 0; k < cols; k++) {
      var o = 3 * ((rows - 1) * cols + k);
      radius += Math.hypot(p[o] - last[0], p[o + 1] - last[1], p[o + 2] - last[2]) / cols;
    }
    for (var a = 0; a < 3; a++) p[3 * n + a] = last[a] + (dir[a] / len) * radius * dome;
  }

  /**
   * A closed wall from two refined layers (outer, inner) joined at the first row by a rim strip.
   * The rim uses its own copies of the first rows, so the edge stays sharp.
   */
  function shellTopology(ref) {
    var layer = ref.size, cols = ref.cols;
    var outerRing = 2 * layer, innerRing = outerRing + cols, total = innerRing + cols;
    var tris = Array.from(ref.tris);
    for (var i = 0; i < ref.tris.length; i++) tris.push(ref.tris[i] + layer);
    var cSpan = ref.wrap ? cols : cols - 1;
    for (var e = 0; e < cSpan; e++) {
      var t = outerRing + e, n = outerRing + (e + 1) % cols, r = innerRing + e, a = innerRing + (e + 1) % cols;
      tris.push(t, r, n, n, r, a);
    }
    var grid = Array.from(ref.lines);
    for (i = 0; i < ref.lines.length; i++) grid.push(ref.lines[i] + layer);
    for (e = 0; e < cols; e += ref.S) grid.push(outerRing + e, innerRing + e);
    var inner = Array.from(ref.lines, function (x) { return x + layer; });
    var outer = Array.from(ref.lines);
    return {
      layer: layer, outerRing: outerRing, innerRing: innerRing, total: total,
      tris: new Uint32Array(tris), grid: new Uint32Array(grid), inner: new Uint32Array(inner), outer: new Uint32Array(outer)
    };
  }

  function copyRims(arr, shell, cols, k) {
    arr.copyWithin(shell.outerRing * k, 0, cols * k);
    arr.copyWithin(shell.innerRing * k, shell.layer * k, (shell.layer + cols) * k);
  }

  /** Quad edges of a coarse rows × cols grid, as index pairs (no triangle diagonals). */
  function quadEdges(rows, cols, wrap) {
    var out = [];
    for (var r = 0; r < rows; r++) {
      for (var c = 0; c < cols; c++) {
        var a = r * cols + c;
        if (wrap || c + 1 < cols) out.push(a, r * cols + (c + 1) % cols);
        if (r + 1 < rows) out.push(a, (r + 1) * cols + c);
      }
    }
    return new Uint32Array(out);
  }

  /** Unique triangle edges of an index buffer. */
  function triangleEdges(indices) {
    var seen = {}, out = [];
    for (var i = 0; i + 2 < indices.length; i += 3) {
      for (var e = 0; e < 3; e++) {
        var a = indices[i + e], b = indices[i + (e + 1) % 3];
        var key = a < b ? a + "_" + b : b + "_" + a;
        if (!seen[key]) { seen[key] = 1; out.push(a, b); }
      }
    }
    return new Uint32Array(out);
  }

  /** Area-weighted vertex normals (three.js computeVertexNormals). */
  function computeNormals(pos, indices, out) {
    out.fill(0);
    for (var i = 0; i + 2 < indices.length; i += 3) {
      var a = 3 * indices[i], b = 3 * indices[i + 1], c = 3 * indices[i + 2];
      var abx = pos[b] - pos[a], aby = pos[b + 1] - pos[a + 1], abz = pos[b + 2] - pos[a + 2];
      var acx = pos[c] - pos[a], acy = pos[c + 1] - pos[a + 1], acz = pos[c + 2] - pos[a + 2];
      var nx = aby * acz - abz * acy, ny = abz * acx - abx * acz, nz = abx * acy - aby * acx;
      out[a] += nx; out[a + 1] += ny; out[a + 2] += nz;
      out[b] += nx; out[b + 1] += ny; out[b + 2] += nz;
      out[c] += nx; out[c + 1] += ny; out[c + 2] += nz;
    }
    for (var v = 0; v < out.length; v += 3) {
      var l = Math.hypot(out[v], out[v + 1], out[v + 2]);
      if (l > 0) { out[v] /= l; out[v + 1] /= l; out[v + 2] /= l; }
    }
  }

  // ---------------------------------------------------------------------------
  // Shaders
  // ---------------------------------------------------------------------------

  // three.js tone mapping and output transfer, so colours match a default r3f canvas
  var OUTPUT_GLSL = [
    "vec3 fkSrgbToLinear(vec3 c) {",
    "  return mix(pow(c * 0.9478672986 + vec3(0.0521327014), vec3(2.4)), c * 0.0773993808, vec3(lessThanEqual(c, vec3(0.04045))));",
    "}",
    "vec3 fkLinearToSrgb(vec3 c) {",
    "  return mix(pow(c, vec3(0.41666)) * 1.055 - vec3(0.055), c * 12.92, vec3(lessThanEqual(c, vec3(0.0031308))));",
    "}",
    "vec3 fkRRTAndODTFit(vec3 v) {",
    "  vec3 a = v * (v + 0.0245786) - 0.000090537;",
    "  vec3 b = v * (0.983729 * v + 0.4329510) + 0.238081;",
    "  return a / b;",
    "}",
    "vec3 fkACES(vec3 color, float exposure) {",
    "  const mat3 ACESInputMat = mat3(vec3(0.59719, 0.07600, 0.02840), vec3(0.35458, 0.90834, 0.13383), vec3(0.04823, 0.01566, 0.83777));",
    "  const mat3 ACESOutputMat = mat3(vec3(1.60475, -0.10208, -0.00327), vec3(-0.53108, 1.10813, -0.07276), vec3(-0.07367, -0.00605, 1.07602));",
    "  color *= exposure / 0.6;",
    "  color = ACESInputMat * color;",
    "  color = fkRRTAndODTFit(color);",
    "  color = ACESOutputMat * color;",
    "  return clamp(color, 0.0, 1.0);",
    "}",
    "vec3 fkOutput(vec3 linearColor, float toneMap, float exposure) {",
    "  vec3 c = toneMap > 0.5 ? fkACES(linearColor, exposure) : clamp(linearColor, 0.0, 1.0);",
    "  return fkLinearToSrgb(c);",
    "}"
  ].join("\n");

  var FIELD_VS = [
    "precision highp float;",
    "attribute vec3 position;",
    "attribute vec3 normal;",
    "attribute float fieldValue;",
    "attribute float fieldDim;",
    "attribute float fieldClip;",
    "uniform mat4 worldView;",
    "uniform mat4 projection;",
    "uniform float vMin;",
    "uniform float vMax;",
    "uniform float depthBias;",
    "varying float vValue;",
    "varying float vT;",
    "varying float vDimV;",
    "varying float vClipV;",
    "varying vec3 vNormalV;",
    "varying vec3 vViewPos;",
    "void main() {",
    "  vValue = fieldValue;",
    "  vT = clamp((fieldValue - vMin) / max(vMax - vMin, 1e-6), 0.0, 1.0);",
    "  vDimV = fieldDim;",
    "  vClipV = fieldClip;",
    "  vNormalV = normalize(mat3(worldView) * normal);",
    "  vec4 mv = worldView * vec4(position, 1.0);",
    "  if (depthBias != 0.0) mv.xyz += normalize(mv.xyz) * depthBias;",
    "  vViewPos = mv.xyz;",
    "  gl_Position = projection * mv;",
    "}"
  ].join("\n");

  var FIELD_FS = [
    "#extension GL_OES_standard_derivatives : enable",
    "precision highp float;",
    "uniform sampler2D ramp;",
    "uniform float edges[" + MAX_EDGES + "];",
    "uniform float nEdges;",
    "uniform vec3 contourColor;",
    "uniform float contourStrength;",
    "uniform vec2 contourWidth;",
    "uniform vec3 dimColor;",
    "uniform float dimStrength;",
    "uniform float clipAbove;",
    "uniform float lit;",
    "uniform vec3 keyDir;",
    "uniform vec3 fillDir;",
    "uniform vec4 lightTerms;",   // ambient, key, fill, specular
    "uniform vec4 rimTerms;",     // shininess, rim strength, rim power, rim whiteness
    "uniform float viewZSign;",
    "uniform float alpha;",
    "varying float vValue;",
    "varying float vT;",
    "varying float vDimV;",
    "varying float vClipV;",
    "varying vec3 vNormalV;",
    "varying vec3 vViewPos;",
    "void main() {",
    "  if (vClipV > clipAbove) discard;",
    "  vec3 base = texture2D(ramp, vec2(vT, 0.5)).rgb;",
    "  float fw = max(fwidth(vValue), 1e-5), line = 0.0;",
    "  for (int i = 0; i < " + MAX_EDGES + "; i++) {",
    "    if (float(i) >= nEdges) break;",
    "    line = max(line, 1.0 - smoothstep(contourWidth.x * fw, contourWidth.y * fw, abs(vValue - edges[i])));",
    "  }",
    "  base = mix(base, contourColor, contourStrength * line);",
    "  base = mix(base, dimColor, clamp(vDimV, 0.0, 1.0) * dimStrength);",
    "  vec3 color = base;",
    "  if (lit > 0.5) {",
    "    vec3 N = normalize(vNormalV);",
    "    vec3 V = normalize(-vViewPos);",
    "    if (dot(N, V) < 0.0) N = -N;",
    "    vec3 L1 = normalize(vec3(keyDir.xy, keyDir.z * viewZSign));",
    "    vec3 L2 = normalize(vec3(fillDir.xy, fillDir.z * viewZSign));",
    "    float diffuse = lightTerms.x + lightTerms.y * max(dot(N, L1), 0.0) + lightTerms.z * max(dot(N, L2), 0.0);",
    "    float spec = pow(max(dot(N, normalize(L1 + V)), 0.0), rimTerms.x) * lightTerms.w;",
    "    float rim = pow(1.0 - max(dot(N, V), 0.0), rimTerms.z);",
    "    color = base * diffuse + spec + rim * rimTerms.y * mix(base, vec3(1.0), rimTerms.w);",
    "  }",
    "  gl_FragColor = vec4(color, alpha);",
    "}"
  ].join("\n");

  var SURFACE_VS = [
    "precision highp float;",
    "attribute vec3 position;",
    "attribute vec3 normal;",
    "uniform mat4 world;",
    "uniform mat4 view;",
    "uniform mat4 projection;",
    "uniform float depthBias;",
    "varying vec3 vWorldPos;",
    "varying vec3 vWorldNormal;",
    "void main() {",
    "  vec4 wp = world * vec4(position, 1.0);",
    "  vWorldPos = wp.xyz;",
    "  vWorldNormal = mat3(world) * normal;",
    "  vec4 mv = view * wp;",
    "  if (depthBias != 0.0) mv.xyz += normalize(mv.xyz) * depthBias;",
    "  gl_Position = projection * mv;",
    "}"
  ].join("\n");

  var SURFACE_FS = [
    "#extension GL_OES_standard_derivatives : enable",
    "precision highp float;",
    "#define FK_PI 3.141592653589793",
    "#define FK_RECIPROCAL_PI 0.3183098861837907",
    "uniform vec3 cameraPosition;",
    "uniform vec3 albedo;",          // linear
    "uniform float opacity;",
    "uniform float roughness;",
    "uniform float metalness;",
    "uniform float shading;",        // 0 = basic (unlit), 1 = standard
    "uniform float useNormals;",     // 0 = no normals (three.js without a normal attribute)
    "uniform vec3 ambientLight;",    // linear colour × intensity
    "uniform vec3 hemiSky;",
    "uniform vec3 hemiGround;",
    "uniform vec3 hemiDir;",
    "uniform vec3 dirDirs[" + MAX_DIR_LIGHTS + "];",
    "uniform vec3 dirColors[" + MAX_DIR_LIGHTS + "];",
    "uniform float nDirLights;",
    "uniform float toneMap;",
    "uniform float exposure;",
    "varying vec3 vWorldPos;",
    "varying vec3 vWorldNormal;",
    OUTPUT_GLSL,
    "vec3 fkFresnel(vec3 f0, float f90, float dotVH) {",
    "  float fresnel = exp2((-5.55473 * dotVH - 6.98316) * dotVH);",
    "  return f0 * (1.0 - fresnel) + f90 * fresnel;",
    "}",
    "float fkVisibility(float alpha, float dotNL, float dotNV) {",
    "  float a2 = alpha * alpha;",
    "  float gv = dotNL * sqrt(a2 + (1.0 - a2) * dotNV * dotNV);",
    "  float gl = dotNV * sqrt(a2 + (1.0 - a2) * dotNL * dotNL);",
    "  return 0.5 / max(gv + gl, 1e-6);",
    "}",
    "float fkGGX(float alpha, float dotNH) {",
    "  float a2 = alpha * alpha;",
    "  float d = dotNH * dotNH * (a2 - 1.0) + 1.0;",
    "  return FK_RECIPROCAL_PI * a2 / (d * d);",
    "}",
    "void main() {",
    "  vec3 color;",
    "  if (shading < 0.5) {",
    "    color = albedo;",
    "  } else {",
    "    vec3 V = normalize(cameraPosition - vWorldPos);",
    "    vec3 N = vec3(0.0);",
    "    float geometryRoughness = 0.0;",
    "    if (useNormals > 0.5) {",
    "      N = normalize(vWorldNormal);",
    "      vec3 fn = normalize(cross(dFdx(vWorldPos), dFdy(vWorldPos)));",
    "      if (dot(fn, V) < 0.0) fn = -fn;",
    "      if (dot(N, fn) < 0.0) N = -N;",
    "      vec3 dxy = max(abs(dFdx(N)), abs(dFdy(N)));",
    "      geometryRoughness = max(max(dxy.x, dxy.y), dxy.z);",
    "    }",
    "    vec3 diffuseColor = albedo * (1.0 - metalness);",
    "    vec3 f0 = mix(vec3(0.04), albedo, metalness);",
    "    float rough = min(max(roughness, 0.0525) + geometryRoughness, 1.0);",
    "    float alphaR = rough * rough;",
    "    float dotNV = clamp(dot(N, V), 0.0, 1.0);",
    "    vec3 directDiffuse = vec3(0.0);",
    "    vec3 directSpecular = vec3(0.0);",
    "    for (int i = 0; i < " + MAX_DIR_LIGHTS + "; i++) {",
    "      if (float(i) >= nDirLights) break;",
    "      vec3 L = normalize(dirDirs[i]);",
    "      float dotNL = clamp(dot(N, L), 0.0, 1.0);",
    "      vec3 irradiance = dotNL * dirColors[i];",
    "      vec3 H = normalize(L + V);",
    "      float dotNH = clamp(dot(N, H), 0.0, 1.0);",
    "      float dotVH = clamp(dot(V, H), 0.0, 1.0);",
    "      vec3 F = fkFresnel(f0, 1.0, dotVH);",
    "      directSpecular += irradiance * F * fkVisibility(alphaR, dotNL, dotNV) * fkGGX(alphaR, dotNH);",
    "      directDiffuse += irradiance * diffuseColor * FK_RECIPROCAL_PI;",
    "    }",
    "    float hemiWeight = 0.5 * dot(N, normalize(hemiDir)) + 0.5;",
    "    vec3 irradiance = ambientLight + mix(hemiGround, hemiSky, hemiWeight);",
    "    vec3 indirectDiffuse = irradiance * diffuseColor * FK_RECIPROCAL_PI;",
    "    color = directDiffuse + directSpecular + indirectDiffuse;",
    "  }",
    "  gl_FragColor = vec4(fkOutput(color, toneMap, exposure), opacity);",
    "}"
  ].join("\n");

  var LINE_VS = [
    "precision highp float;",
    "attribute vec3 position;",
    "attribute vec3 other;",
    "attribute float side;",
    "uniform mat4 world;",
    "uniform mat4 view;",
    "uniform mat4 projection;",
    "uniform vec2 resolution;",
    "uniform float width;",
    "uniform float depthBias;",
    "void main() {",
    "  vec4 va = view * (world * vec4(position, 1.0));",
    "  vec4 vb = view * (world * vec4(other, 1.0));",
    "  if (depthBias != 0.0) { va.xyz += normalize(va.xyz) * depthBias; vb.xyz += normalize(vb.xyz) * depthBias; }",
    "  vec4 a = projection * va;",
    "  vec4 b = projection * vb;",
    "  vec2 sa = a.xy / a.w * resolution;",
    "  vec2 sb = b.xy / b.w * resolution;",
    "  vec2 d = sb - sa;",
    "  float len = length(d);",
    "  vec2 dir = len > 1e-6 ? d / len : vec2(1.0, 0.0);",
    "  vec2 nrm = vec2(-dir.y, dir.x);",
    "  vec2 offset = nrm * side * width;",          // width / 2 per side, × 2 (pixels → NDC over res/2)
    "  gl_Position = a;",
    "  gl_Position.xy += offset / resolution * a.w;",
    "}"
  ].join("\n");

  var LINE_FS = [
    "precision highp float;",
    "uniform vec3 lineColor;",   // linear
    "uniform float opacity;",
    "uniform float toneMap;",
    "uniform float exposure;",
    OUTPUT_GLSL,
    "void main() {",
    "  gl_FragColor = vec4(fkOutput(lineColor, toneMap, exposure), opacity);",
    "}"
  ].join("\n");

  function registerShaders(BABYLON) {
    var store = BABYLON.Effect.ShadersStore;
    store.fkFieldVertexShader = FIELD_VS;
    store.fkFieldFragmentShader = FIELD_FS;
    store.fkSurfaceVertexShader = SURFACE_VS;
    store.fkSurfaceFragmentShader = SURFACE_FS;
    store.fkLineVertexShader = LINE_VS;
    store.fkLineFragmentShader = LINE_FS;
  }

  // ---------------------------------------------------------------------------
  // Defaults
  // ---------------------------------------------------------------------------

  /** The lighting of a default react-three-fiber scene in the reports this kit was built against. */
  var DEFAULT_LIGHT_RIG = {
    ambient: { color: "#ffffff", intensity: 0.5 },
    hemisphere: { sky: "#ffffff", ground: "#444466", intensity: 0.9, direction: [0, 1, 0] },
    directional: [{ direction: [-0.5, -1, 0.2], color: "#ffffff", intensity: 0.35 }]
  };

  var DEFAULT_FIELD_LIGHTING = {
    key: [0.45, 0.65, 0.6], fill: [-0.6, -0.25, 0.45],
    ambient: 0.3, key_strength: 0.68, fill_strength: 0.2,
    specular: 0.28, shininess: 28, rim: 0.5, rim_power: 2.5, rim_white: 0.6
  };

  var DEFAULT_TRANSPORT_THEME = {
    background: "rgba(10,15,30,0.78)", color: "#e8f1ee", muted: "#9db8b3", accent: "#4fc3f7",
    track: "rgba(255,255,255,0.16)", border: "rgba(255,255,255,0.12)",
    font: "12px system-ui, -apple-system, 'Segoe UI', sans-serif", radius: "6px"
  };

  function num(x, fallback) {
    var v = Number(x);
    return isFinite(v) ? v : fallback;
  }

  function assign(target) {
    for (var i = 1; i < arguments.length; i++) {
      var src = arguments[i];
      if (!src) continue;
      for (var k in src) if (Object.prototype.hasOwnProperty.call(src, k)) target[k] = src[k];
    }
    return target;
  }

  function el(tag, style, text) {
    var e = document.createElement(tag);
    if (style) e.style.cssText = style;
    if (text != null) e.textContent = text;
    return e;
  }

  // ---------------------------------------------------------------------------
  // The kit
  // ---------------------------------------------------------------------------

  /**
   * One kit per widget.
   *   host = { BABYLON, scene, engine, camera, container, state, registerNode, registerMaterial,
   *            registerTexture, emit(name, detail) }
   * `state` outlives the kit (the widget disposes its engine when scrolled away): clock, visibility,
   * layout and preset survive a rebuild.
   */
  function FieldKit(host) {
    this.host = host;
    this.BABYLON = host.BABYLON;
    this.scene = host.scene;
    this.engine = host.engine;
    this.camera = host.camera;
    this.state = host.state;
    this.surfaces = {};      // name → { primitive, instances: [] }
    this.order = [];
    this.geometries = {};
    this.views = [];
    this.viewCameras = [];
    this.overlays = [];
    this.active = false;
    this.lastFrameTime = null;
    this.tween = null;
    registerShaders(this.BABYLON);
  }

  FieldKit.isKitPrimitive = function (primitive) {
    return primitive && (primitive.type === "animated_surface3d" || primitive.type === "wide_lines3d");
  };

  FieldKit.sceneUsesKit = function (sceneOptions, objects) {
    if (sceneOptions && (sceneOptions.playback || sceneOptions.views || sceneOptions.geometries ||
        (sceneOptions.camera && sceneOptions.camera.presets))) {
      return true;
    }
    return (objects || []).some(FieldKit.isKitPrimitive);
  };

  FieldKit.prototype.configure = function (sceneOptions) {
    var opts = sceneOptions || {};
    this.options = opts;
    var render = opts.render || {};
    this.toneMap = render.tone_mapping === "none" ? 0 : 1;
    this.exposure = num(render.exposure, 1);
    this.lightRig = this.resolveLightRig(render.light_rig);

    var dpr = render.device_pixel_ratio;
    if (dpr != null) {
      // The runtime sizes the canvas by its width/height attributes; once the
      // buffer is scaled for a high-DPI screen the CSS size must stay put.
      var canvas = this.engine.getRenderingCanvas && this.engine.getRenderingCanvas();
      if (canvas) {
        canvas.style.width = "100%";
        canvas.style.height = "100%";
        canvas.style.display = "block";
      }
      var ratio = dpr === "auto" ? Math.min(root.devicePixelRatio || 1, num(render.max_device_pixel_ratio, 2)) : num(dpr, 1);
      this.engine.setHardwareScalingLevel(1 / Math.max(0.25, ratio));
    }

    // geometries
    var geos = opts.geometries || {};
    this.geometrySpecs = geos;
    this.geometries = {};

    // clock
    var pb = opts.playback || null;
    var st = this.state;
    var nPhases = pb ? Math.max(1, num(pb.n_phases, 1)) : 1;
    st.nPhases = nPhases;
    st.fps = pb ? num(pb.fps, 12) : 12;
    st.loop = pb ? pb.loop !== false : true;
    st.marks = pb && Array.isArray(pb.marks) ? pb.marks.map(function (m) {
      return { at: num(m.at, 0), label: String(m.label == null ? m.at : m.label) };
    }) : [];
    if (st.phase == null || !st.configured) {
      st.phase = pb ? Math.max(0, Math.min(nPhases - 1, num(pb.phase, 0))) : 0;
      st.playing = pb ? !!pb.autoplay : false;
    }
    st.phase = Math.max(0, Math.min(nPhases - (st.loop ? 1e-6 : 1), st.phase));
    st.configured = true;

    // views
    this.views = Array.isArray(opts.views) ? opts.views.map(function (v, i) {
      return assign({ index: i }, v, { name: String(v.name == null ? "view" + i : v.name) });
    }) : [];
    if (this.views.length > 28) this.views = this.views.slice(0, 28);
    if (!st.layout) {
      var layout = opts.layout && opts.layout.views;
      st.layout = Array.isArray(layout) ? layout.map(String) : this.views.map(function (v) { return v.name; });
    }
    if (!st.viewClocks) st.viewClocks = {};
    if (!st.hidden) st.hidden = {};
    this.active = true;
  };

  FieldKit.prototype.resolveLightRig = function (rig) {
    rig = rig || DEFAULT_LIGHT_RIG;
    var amb = rig.ambient || { color: "#ffffff", intensity: 0 };
    var hemi = rig.hemisphere || { sky: "#000000", ground: "#000000", intensity: 0, direction: [0, 1, 0] };
    var dirs = (rig.directional || []).slice(0, MAX_DIR_LIGHTS);
    function lin(c, k) { return srgbToLinear(parseColor(c)).map(function (x) { return x * k; }); }
    return {
      ambient: lin(amb.color || "#ffffff", num(amb.intensity, 0)),
      hemiSky: lin(hemi.sky || "#ffffff", num(hemi.intensity, 0)),
      hemiGround: lin(hemi.ground || "#000000", num(hemi.intensity, 0)),
      hemiDir: hemi.direction || [0, 1, 0],
      dirDirs: dirs.map(function (d) {
        // a light's direction is where it shines FROM (three.js: position − target), like `position` there
        var v = d.position || (d.direction ? d.direction : [0, 1, 0]);
        return v;
      }),
      dirColors: dirs.map(function (d) { return lin(d.color || "#ffffff", num(d.intensity, 1)); })
    };
  };

  // ---- geometry sources -----------------------------------------------------

  /** A source's per-phase arrays: { phases: [Float32Array] }, cached by name. */
  FieldKit.prototype.resolveSource = function (src, label) {
    if (src == null) return null;
    if (typeof src === "string") {
      if (this.geometries[src]) return this.geometries[src];
      var spec = this.geometrySpecs[src];
      if (!spec) throw new Error("fieldkit: no geometry named " + src);
      var resolved = this.resolveSource(spec, src);
      this.geometries[src] = resolved;
      return resolved;
    }
    if (Array.isArray(src)) return { phases: toPhaseList(src) };
    if (src.phases) return { phases: toPhaseList(src.phases) };
    if (src.embed) return this.resolveEmbed(src.embed);
    if (src.vertices) return { phases: [toF32(src.vertices)] };
    throw new Error("fieldkit: unreadable geometry " + (label || ""));
  };

  /**
   * Vertices embedded in two animated layers: per vertex 4 corner indices + weights in each layer,
   * and a blend t (0 = first layer, 1 = second). Evaluated once per phase.
   */
  FieldKit.prototype.resolveEmbed = function (embed) {
    var layers = (embed.layers || []).map(function (l) { return this.resolveSource(l); }, this);
    if (layers.length < 1) throw new Error("fieldkit: embed needs layers");
    var a = layers[0], b = layers[1] || layers[0];
    var index = toU32(embed.index), weight = toF32(embed.weight);
    var t = embed.t != null ? toF32(embed.t) : null;
    var k = num(embed.corners, 4);
    var n = weight.length / k;
    var nPhases = Math.max(a.phases.length, b.phases.length);
    var phases = [];
    for (var p = 0; p < nPhases; p++) {
      var A = a.phases[Math.min(p, a.phases.length - 1)], Bp = b.phases[Math.min(p, b.phases.length - 1)];
      var out = new Float32Array(n * 3);
      for (var v = 0; v < n; v++) {
        var tv = t ? t[v] : 0;
        for (var c = 0; c < 3; c++) {
          var inner = 0, outer = 0;
          for (var j = 0; j < k; j++) {
            var ix = 3 * index[v * k + j] + c, wj = weight[v * k + j];
            inner += wj * A[ix];
            outer += wj * Bp[ix];
          }
          out[3 * v + c] = (1 - tv) * inner + tv * outer;
        }
      }
      phases.push(out);
    }
    return { phases: phases };
  };

  // ---- clocks -----------------------------------------------------------------

  FieldKit.prototype.viewClock = function (viewName, primitive) {
    if (primitive && primitive.clock != null && primitive.clock !== "live") {
      return clockPhase(primitive.clock);
    }
    var st = this.state;
    if (viewName && st.viewClocks[viewName] != null) {
      var o = st.viewClocks[viewName];
      if (o !== "live") return clockPhase(o);
      return null;
    }
    var view = this.views.find(function (v) { return v.name === viewName; });
    if (view && view.clock != null && view.clock !== "live") return clockPhase(view.clock);
    return null;   // live
  };

  function clockPhase(c) {
    if (typeof c === "number") return c;
    if (c && c.phase != null) return num(c.phase, 0);
    return 0;
  }

  // ---- primitives ---------------------------------------------------------------

  FieldKit.prototype.addPrimitive = function (primitive, index) {
    var name = String(primitive.name || (primitive.type + index));
    var entry = { name: name, primitive: primitive, instances: [] };
    var viewNames = this.views.length
      ? (Array.isArray(primitive.views) ? primitive.views.map(String) : this.views.map(function (v) { return v.name; }))
      : [null];
    viewNames.forEach(function (viewName) {
      var view = viewName == null ? null : this.views.find(function (v) { return v.name === viewName; });
      if (viewName != null && !view) return;
      var inst = primitive.type === "wide_lines3d"
        ? this.buildStaticLines(primitive, name, view)
        : this.buildSurface(primitive, name, view);
      if (inst) entry.instances.push(inst);
    }, this);
    this.surfaces[name] = entry;
    this.order.push(name);
    this.applyVisibility(name);
    return entry;
  };

  FieldKit.prototype.layerMaskFor = function (view) {
    if (!view) return 0x0FFFFFFF;
    return 1 << view.index;
  };

  FieldKit.prototype.buildSurface = function (primitive, name, view) {
    var BABYLON = this.BABYLON, scene = this.scene;
    var src = this.resolveSource(primitive.positions || primitive.geometry || primitive.phases ||
      (primitive.embed ? { embed: primitive.embed } : null), name);
    if (!src) throw new Error("fieldkit: " + name + " has no positions");
    var innerSrc = primitive.shell && primitive.shell.inner ? this.resolveSource(primitive.shell.inner, name + " inner") : null;
    var grid = primitive.grid || null;
    var S = grid ? Math.max(1, Math.round(num(grid.subdivide, 1))) : 1;
    var inst = {
      name: name, primitive: primitive, view: view, viewName: view ? view.name : null,
      src: src, innerSrc: innerSrc, grid: grid, lines: [], lastKey: null, kit: this
    };
    var coarseLen = src.phases[0].length;
    inst.coarse = new Float32Array(coarseLen);
    if (innerSrc) inst.coarseInner = new Float32Array(innerSrc.phases[0].length);

    var indices;
    if (grid) {
      var rows = num(grid.rows, 0), cols = num(grid.cols, 0);
      if (rows * cols * 3 !== coarseLen) throw new Error("fieldkit: " + name + " grid " + rows + "x" + cols + " does not match " + coarseLen / 3 + " vertices");
      var wrap = grid.wrap_cols !== false;
      inst.ref = refinement(rows, cols, S, wrap, !!grid.cap);
      inst.shell = innerSrc ? shellTopology(inst.ref) : null;
      inst.nVerts = inst.shell ? inst.shell.total : inst.ref.size;
      indices = inst.shell ? inst.shell.tris : inst.ref.tris;
    } else {
      inst.nVerts = coarseLen / 3;
      indices = primitive.indices != null ? toU32(primitive.indices) : null;
      if (!indices) {
        indices = new Uint32Array(inst.nVerts);
        for (var i = 0; i < inst.nVerts; i++) indices[i] = i;
      }
      if (primitive.reverse_winding) {
        for (i = 0; i + 2 < indices.length; i += 3) { var tmp = indices[i + 1]; indices[i + 1] = indices[i + 2]; indices[i + 2] = tmp; }
      }
    }
    inst.indices = indices;
    inst.positions = new Float32Array(inst.nVerts * 3);
    inst.normals = new Float32Array(inst.nVerts * 3);

    var mesh = new BABYLON.Mesh(name + (view ? "@" + view.name : ""), scene);
    mesh.layerMask = this.layerMaskFor(view);
    mesh.isPickable = primitive.pickable !== false;
    mesh.alwaysSelectAsActiveMesh = true;
    mesh.metadata = { babylonian: { kind: "animated_surface3d", name: name, view: inst.viewName } };
    var vd = new BABYLON.VertexData();
    vd.positions = inst.positions;
    vd.normals = inst.normals;
    vd.indices = indices;
    vd.applyToMesh(mesh, true);
    inst.mesh = this.host.registerNode(mesh);

    // field channels
    var mat = primitive.material || { type: "surface" };
    inst.materialSpec = mat;
    if ((mat.type || "surface") === "field") {
      inst.fieldValue = new Float32Array(inst.nVerts);
      inst.fieldDim = new Float32Array(inst.nVerts);
      inst.fieldClip = new Float32Array(inst.nVerts);
      mesh.setVerticesData("fieldValue", inst.fieldValue, true, 1);
      mesh.setVerticesData("fieldDim", inst.fieldDim, true, 1);
      mesh.setVerticesData("fieldClip", inst.fieldClip, true, 1);
      this.setInstanceField(inst, primitive.field || {});
    }
    inst.material = this.buildMaterial(inst, mat);
    mesh.material = inst.material;
    var ro = num(primitive.render_order, 0);
    mesh.alphaIndex = ro;
    inst.renderOrder = ro;

    // lines riding on this surface
    var lineSpecs = primitive.lines ? (Array.isArray(primitive.lines) ? primitive.lines : [primitive.lines]) : [];
    if (primitive.wireframe) lineSpecs = lineSpecs.concat([assign({ edges: grid ? "grid" : "triangles" }, primitive.wireframe === true ? {} : primitive.wireframe)]);
    lineSpecs.forEach(function (spec, k) {
      var pairs = this.edgePairs(inst, spec.edges);
      if (!pairs || !pairs.length) return;
      inst.lines.push(this.buildLines(name + "-lines" + k, pairs, spec, view, inst));
    }, this);

    this.updateInstance(inst, true);
    return inst;
  };

  FieldKit.prototype.edgePairs = function (inst, edges) {
    if (Array.isArray(edges) || isBlob(edges)) return toU32(edges);
    var key = edges || "grid";
    if (inst.ref) {
      if (key === "grid") return inst.shell ? inst.shell.grid : inst.ref.lines;
      if (key === "outer_grid") return inst.shell ? inst.shell.outer : inst.ref.lines;
      if (key === "inner_grid") return inst.shell ? inst.shell.inner : null;
      if (key === "triangles") return triangleEdges(inst.indices);
    } else if (inst.grid || inst.primitive.quad_grid) {
      var g = inst.grid || inst.primitive.quad_grid;
      if (key === "grid" || key === "quads") return quadEdges(num(g.rows, 0), num(g.cols, 0), g.wrap_cols !== false);
    }
    if (key === "quads" && inst.primitive.quad_grid) {
      var q = inst.primitive.quad_grid;
      return quadEdges(num(q.rows, 0), num(q.cols, 0), q.wrap_cols !== false);
    }
    return triangleEdges(inst.indices);
  };

  // ---- materials -----------------------------------------------------------------

  FieldKit.prototype.commonMaterial = function (material, spec, transparent) {
    var BABYLON = this.BABYLON;
    var doubleSided = spec.double_sided !== false;
    material.backFaceCulling = !doubleSided;
    if (transparent) {
      material.alphaMode = BABYLON.Constants.ALPHA_COMBINE;
      if (doubleSided && spec.separate_culling_pass !== false) {
        // three.js draws a double-sided translucent surface back faces first, then front faces
        material.backFaceCulling = true;
        material.separateCullingPass = true;
      }
    }
    var depthWrite = spec.depth_write != null ? !!spec.depth_write : !transparent || num(spec.alpha, 1) >= 0.5;
    material.disableDepthWrite = !depthWrite;
    if (spec.depth_test === false) material.depthFunction = BABYLON.Constants.ALWAYS;
    if (spec.polygon_offset) {
      material.zOffset = num(spec.polygon_offset === true ? 1 : spec.polygon_offset, 1);
      material.zOffsetUnits = material.zOffset;
    }
  };

  FieldKit.prototype.buildMaterial = function (inst, spec) {
    var type = spec.type || "surface";
    if (type === "field") return this.buildFieldMaterial(inst, spec);
    return this.buildSurfaceMaterial(inst, spec);
  };

  FieldKit.prototype.buildFieldMaterial = function (inst, spec) {
    var BABYLON = this.BABYLON, scene = this.scene;
    var alpha = num(spec.alpha, 1);
    var transparent = alpha < 1;
    var material = new BABYLON.ShaderMaterial(inst.name + "-field", scene, { vertex: "fkField", fragment: "fkField" }, {
      attributes: ["position", "normal", "fieldValue", "fieldDim", "fieldClip"],
      uniforms: ["worldView", "projection", "vMin", "vMax", "depthBias", "edges", "nEdges", "contourColor",
        "contourStrength", "contourWidth", "dimColor", "dimStrength", "clipAbove", "lit", "keyDir", "fillDir",
        "lightTerms", "rimTerms", "viewZSign", "alpha"],
      samplers: ["ramp"],
      needAlphaBlending: transparent
    });
    this.commonMaterial(material, spec, transparent);
    if (spec.polygon_offset == null && (inst.primitive.lines || inst.primitive.wireframe)) {
      material.zOffset = 1;
      material.zOffsetUnits = 1;
    }
    this.host.registerMaterial(material);
    this.applyFieldSpec(inst, material, spec);
    return material;
  };

  FieldKit.prototype.applyFieldSpec = function (inst, material, spec) {
    var BABYLON = this.BABYLON;
    var limits = Array.isArray(spec.limits) ? spec.limits.map(Number) : [0, 1];
    if (spec.ramp && spec.ramp.limits && !spec.limits) limits = spec.ramp.limits.map(Number);
    var colors = rampColors(spec.ramp, limits);
    if (inst.rampTexture) inst.rampTexture.dispose();
    inst.rampTexture = this.host.registerTexture(makeRampTexture(BABYLON, this.scene, colors, inst.name + "-ramp"));
    material.setTexture("ramp", inst.rampTexture);
    material.setFloat("vMin", limits[0]);
    material.setFloat("vMax", limits[1]);
    var edges = contourValues(spec.contours, spec.ramp, limits).slice(0, MAX_EDGES);
    var padded = new Array(MAX_EDGES).fill(0);
    edges.forEach(function (e, i) { padded[i] = e; });
    material.setFloats("edges", padded);
    material.setFloat("nEdges", edges.length);
    var cc = parseColor(spec.contour_color || "#ffffff");
    material.setVector3("contourColor", new BABYLON.Vector3(cc[0], cc[1], cc[2]));
    material.setFloat("contourStrength", num(spec.contour_strength, 0.32));
    var cw = Array.isArray(spec.contour_width) ? spec.contour_width : [0.6, 1.6];
    material.setVector2("contourWidth", new BABYLON.Vector2(num(cw[0], 0.6), num(cw[1], 1.6)));
    var dc = parseColor(spec.dim_color || [0.16, 0.19, 0.27]);
    material.setVector3("dimColor", new BABYLON.Vector3(dc[0], dc[1], dc[2]));
    material.setFloat("dimStrength", num(spec.dim_strength, 0.82));
    material.setFloat("clipAbove", spec.clip_above == null ? 1e30 : num(spec.clip_above, 1e30));
    var lighting = spec.lighting === undefined ? "studio" : spec.lighting;
    var L = lighting && typeof lighting === "object" ? assign({}, DEFAULT_FIELD_LIGHTING, lighting) : DEFAULT_FIELD_LIGHTING;
    material.setFloat("lit", lighting === "none" || lighting === false || lighting === null ? 0 : 1);
    material.setVector3("keyDir", BABYLON.Vector3.FromArray(L.key));
    material.setVector3("fillDir", BABYLON.Vector3.FromArray(L.fill));
    material.setVector4("lightTerms", new BABYLON.Vector4(L.ambient, L.key_strength, L.fill_strength, L.specular));
    material.setVector4("rimTerms", new BABYLON.Vector4(L.shininess, L.rim, L.rim_power, L.rim_white));
    material.setFloat("viewZSign", this.scene.useRightHandedSystem ? 1 : -1);
    material.setFloat("alpha", num(spec.alpha, 1));
    material.setFloat("depthBias", num(inst.primitive.depth_bias, 0));
    inst.limits = limits;
    inst.rampColors = colors;
  };

  FieldKit.prototype.buildSurfaceMaterial = function (inst, spec) {
    var BABYLON = this.BABYLON, scene = this.scene;
    var alpha = num(spec.alpha, 1);
    var transparent = alpha < 1;
    var material = new BABYLON.ShaderMaterial(inst.name + "-surface", scene, { vertex: "fkSurface", fragment: "fkSurface" }, {
      attributes: ["position", "normal"],
      uniforms: ["world", "view", "projection", "cameraPosition", "depthBias", "albedo", "opacity", "roughness",
        "metalness", "shading", "useNormals", "ambientLight", "hemiSky", "hemiGround", "hemiDir", "dirDirs",
        "dirColors", "nDirLights", "toneMap", "exposure"],
      needAlphaBlending: transparent
    });
    this.commonMaterial(material, spec, transparent);
    this.host.registerMaterial(material);
    this.applySurfaceSpec(inst, material, spec);
    return material;
  };

  FieldKit.prototype.applySurfaceSpec = function (inst, material, spec) {
    var BABYLON = this.BABYLON;
    var albedo = srgbToLinear(parseColor(spec.color || "#9aa1b2"));
    material.setVector3("albedo", new BABYLON.Vector3(albedo[0], albedo[1], albedo[2]));
    material.setFloat("opacity", num(spec.alpha, 1));
    material.setFloat("roughness", num(spec.roughness, 0.8));
    material.setFloat("metalness", num(spec.metalness, 0));
    var shading = spec.shading || "standard";
    material.setFloat("shading", shading === "basic" || shading === "unlit" ? 0 : 1);
    material.setFloat("useNormals", spec.normals === false ? 0 : 1);
    var rig = spec.light_rig ? this.resolveLightRig(spec.light_rig) : this.lightRig;
    material.setVector3("ambientLight", BABYLON.Vector3.FromArray(rig.ambient));
    material.setVector3("hemiSky", BABYLON.Vector3.FromArray(rig.hemiSky));
    material.setVector3("hemiGround", BABYLON.Vector3.FromArray(rig.hemiGround));
    material.setVector3("hemiDir", BABYLON.Vector3.FromArray(rig.hemiDir));
    var dirs = [], cols = [];
    for (var i = 0; i < MAX_DIR_LIGHTS; i++) {
      var d = rig.dirDirs[i] || [0, 1, 0], c = rig.dirColors[i] || [0, 0, 0];
      dirs.push(d[0], d[1], d[2]);
      cols.push(c[0], c[1], c[2]);
    }
    material.setArray3("dirDirs", dirs);
    material.setArray3("dirColors", cols);
    material.setFloat("nDirLights", rig.dirDirs.length);
    var tm = spec.tone_mapping != null ? (spec.tone_mapping === "none" ? 0 : 1) : this.toneMap;
    material.setFloat("toneMap", tm);
    material.setFloat("exposure", this.exposure);
    material.setFloat("depthBias", num(inst.primitive.depth_bias, 0));
    inst.needsNormals = shading !== "basic" && shading !== "unlit" && spec.normals !== false;
  };

  // ---- wide lines ------------------------------------------------------------------

  FieldKit.prototype.buildLineMaterial = function (name, spec) {
    var BABYLON = this.BABYLON, scene = this.scene, engine = this.engine;
    var material = new BABYLON.ShaderMaterial(name + "-mat", scene, { vertex: "fkLine", fragment: "fkLine" }, {
      attributes: ["position", "other", "side"],
      uniforms: ["world", "view", "projection", "resolution", "width", "depthBias", "lineColor", "opacity", "toneMap", "exposure"],
      needAlphaBlending: true
    });
    material.backFaceCulling = false;
    material.alphaMode = BABYLON.Constants.ALPHA_COMBINE;
    material.disableDepthWrite = spec.depth_write !== true;
    if (spec.depth_test === false) material.depthFunction = BABYLON.Constants.ALWAYS;
    var color = srgbToLinear(parseColor(spec.color || "#ffffff"));
    material.setVector3("lineColor", new BABYLON.Vector3(color[0], color[1], color[2]));
    material.setFloat("opacity", num(spec.alpha, 1));
    material.setFloat("width", num(spec.width_px, 1));
    material.setFloat("depthBias", num(spec.depth_bias, 0));
    var tm = spec.tone_mapping != null ? (spec.tone_mapping === "none" ? 0 : 1) : this.toneMap;
    material.setFloat("toneMap", tm);
    material.setFloat("exposure", this.exposure);
    var resolution = new BABYLON.Vector2(1, 1);
    material.onBindObservable.add(function () {
      var cam = scene.activeCamera;
      var vp = cam && cam.viewport ? cam.viewport : { width: 1, height: 1 };
      resolution.x = engine.getRenderWidth() * vp.width;
      resolution.y = engine.getRenderHeight() * vp.height;
      material.getEffect() && material.getEffect().setFloat2("resolution", resolution.x, resolution.y);
    });
    material.setVector2("resolution", resolution);
    return this.host.registerMaterial(material);
  };

  /** Segments (pairs of vertex indices into `host`'s vertex buffer, or into static points). */
  FieldKit.prototype.buildLines = function (name, pairs, spec, view, hostInst) {
    var BABYLON = this.BABYLON, scene = this.scene;
    var nSeg = pairs.length / 2;
    var position = new Float32Array(nSeg * 4 * 3), other = new Float32Array(nSeg * 4 * 3), side = new Float32Array(nSeg * 4);
    var indices = new Uint32Array(nSeg * 6);
    for (var s = 0; s < nSeg; s++) {
      side[4 * s] = 1; side[4 * s + 1] = -1; side[4 * s + 2] = -1; side[4 * s + 3] = 1;
      var v = 4 * s;
      indices.set([v, v + 1, v + 2, v + 2, v + 1, v + 3], 6 * s);
    }
    var mesh = new BABYLON.Mesh(name + (view ? "@" + view.name : ""), scene);
    mesh.layerMask = this.layerMaskFor(view);
    mesh.isPickable = false;
    mesh.alwaysSelectAsActiveMesh = true;
    mesh.setVerticesData("position", position, true, 3);
    mesh.setVerticesData("other", other, true, 3);
    mesh.setVerticesData("side", side, false, 1);
    mesh.setIndices(indices);
    mesh.material = this.buildLineMaterial(name, spec);
    var ro = num(spec.render_order, hostInst ? hostInst.renderOrder + 0.5 : 0);
    mesh.alphaIndex = ro;
    mesh.metadata = { babylonian: { kind: "wide_lines3d", name: name } };
    this.host.registerNode(mesh);
    return { mesh: mesh, pairs: pairs, position: position, other: other, spec: spec };
  };

  FieldKit.prototype.updateLines = function (line, pos) {
    var pairs = line.pairs, P = line.position, O = line.other;
    for (var s = 0, n = pairs.length / 2; s < n; s++) {
      var a = 3 * pairs[2 * s], b = 3 * pairs[2 * s + 1], o = 12 * s;
      // vertices 0,1 sit at a (other = b); 2,3 at b (other = a), and side flips so the quad is consistent
      for (var c = 0; c < 3; c++) {
        P[o + c] = pos[a + c]; P[o + 3 + c] = pos[a + c]; P[o + 6 + c] = pos[b + c]; P[o + 9 + c] = pos[b + c];
        O[o + c] = pos[b + c]; O[o + 3 + c] = pos[b + c]; O[o + 6 + c] = pos[a + c]; O[o + 9 + c] = pos[a + c];
      }
    }
    line.mesh.updateVerticesData("position", P, false, false);
    line.mesh.updateVerticesData("other", O, false, false);
  };

  FieldKit.prototype.buildStaticLines = function (primitive, name, view) {
    var points = toF32(primitive.points || primitive.vertices);
    var pairs = primitive.segments != null ? toU32(primitive.segments) : (function () {
      var n = points.length / 3, out = [];
      var strip = primitive.strip === true;
      for (var i = 0; i + 1 < n; i += strip ? 1 : 2) out.push(i, i + 1);
      return Uint32Array.from(out);
    })();
    var line = this.buildLines(name, pairs, primitive, view, null);
    line.mesh.alphaIndex = num(primitive.render_order, 0);
    this.updateLines(line, points);
    return { name: name, primitive: primitive, view: view, viewName: view ? view.name : null, lines: [line], static: true, mesh: null };
  };

  // ---- fields ----------------------------------------------------------------------

  FieldKit.prototype.setInstanceField = function (inst, field) {
    inst.fieldSpec = field;
    inst.fieldValues = toPhaseList(field.values != null ? field.values : field);
    inst.fieldInner = field.inner_values != null ? toPhaseList(field.inner_values) : null;
    inst.fieldDims = field.dim != null ? toPhaseList(field.dim) : null;
    inst.fieldClips = field.clip != null ? toPhaseList(field.clip) : null;
    inst.fieldCache = new Map();
    inst.lastFieldKey = null;
  };

  /** The field at native phase f, refined (clamped) onto this instance's vertices. */
  FieldKit.prototype.fieldFor = function (inst, f) {
    function pick(list) { return list ? list[Math.min(f, list.length - 1)] : null; }
    var vals = pick(inst.fieldValues), inner = pick(inst.fieldInner), dims = pick(inst.fieldDims), clips = pick(inst.fieldClips);
    var key = vals;
    var cached = inst.fieldCache.get(key);
    if (cached && cached.inner === inner && cached.dims === dims && cached.clips === clips) return cached;
    var n = inst.nVerts;
    var out = { value: new Float32Array(n), dim: new Float32Array(n), clip: new Float32Array(n), inner: inner, dims: dims, clips: clips };
    var coarseN = inst.src.phases[0].length / 3;
    function packed(a, b, c) {
      var p = new Float32Array(coarseN * 3);
      for (var i = 0; i < coarseN; i++) {
        var va = a ? a[i] : 0;
        p[3 * i] = isFinite(va) ? va : 0;
        p[3 * i + 1] = b ? (isFinite(b[i]) ? b[i] : 0) : 0;
        p[3 * i + 2] = c ? (isFinite(c[i]) ? c[i] : 0) : 0;
      }
      return p;
    }
    if (inst.ref) {
      var ref = inst.ref, layer = ref.size;
      var tmp = new Float32Array(layer * 3);
      refine(ref, packed(vals, dims, clips), 3, [[0, 0], [1, 1], [2, 2]], tmp, true);
      for (var v = 0; v < layer; v++) { out.value[v] = tmp[3 * v]; out.dim[v] = tmp[3 * v + 1]; out.clip[v] = tmp[3 * v + 2]; }
      if (inst.shell) {
        if (inner && inner !== vals) refine(ref, packed(inner, dims, clips), 3, [[0, 0], [1, 1], [2, 2]], tmp, true);
        for (v = 0; v < layer; v++) { out.value[layer + v] = tmp[3 * v]; out.dim[layer + v] = tmp[3 * v + 1]; out.clip[layer + v] = tmp[3 * v + 2]; }
        copyRims(out.value, inst.shell, ref.cols, 1);
        copyRims(out.dim, inst.shell, ref.cols, 1);
        copyRims(out.clip, inst.shell, ref.cols, 1);
      }
    } else {
      for (var i = 0; i < n; i++) {
        var x = vals ? vals[i] : 0;
        out.value[i] = isFinite(x) ? x : 0;
        out.dim[i] = dims ? dims[i] || 0 : 0;
        out.clip[i] = clips ? clips[i] || 0 : 0;
      }
    }
    inst.fieldCache.set(key, out);
    return out;
  };

  // ---- per-frame update ------------------------------------------------------------

  FieldKit.prototype.instancePhase = function (inst) {
    var fixed = this.viewClock(inst.viewName, inst.primitive);
    return fixed == null ? this.state.phase : fixed;
  };

  function blend(phases, f, t, out, loop) {
    var n = phases.length;
    var a = phases[Math.min(f, n - 1)];
    var bIndex = loop ? (f + 1) % n : Math.min(f + 1, n - 1);
    var b = phases[Math.min(bIndex, n - 1)];
    if (t === 0 || a === b) { out.set(a); return; }
    for (var i = 0; i < out.length; i++) out[i] = a[i] + (b[i] - a[i]) * t;
  }

  FieldKit.prototype.updateInstance = function (inst, force) {
    if (inst.static) return;
    var p = this.instancePhase(inst);
    var nSrc = inst.src.phases.length;
    var f = Math.floor(p), t = p - f;
    if (nSrc <= 1) { f = 0; t = 0; }
    f = Math.max(0, Math.min(nSrc - 1, f));
    var key = f + ":" + t;
    if (!force && key === inst.lastKey && !inst.dirty) return;
    inst.lastKey = key;
    inst.dirty = false;

    var pos = inst.positions;
    var loop = this.state.loop;
    blend(inst.src.phases, f, t, inst.coarse, loop);
    if (inst.ref) {
      var ref = inst.ref, layer = ref.size;
      var dome = inst.grid.dome == null ? 0.5 : num(inst.grid.dome, 0.5);
      var outer = pos.subarray(0, layer * 3);
      refine(ref, inst.coarse, 3, [[0, 0], [1, 1], [2, 2]], outer, false);
      domeCap(ref, outer, dome);
      if (inst.shell) {
        blend(inst.innerSrc.phases, Math.min(f, inst.innerSrc.phases.length - 1), t, inst.coarseInner, loop);
        var innerArr = pos.subarray(layer * 3, 2 * layer * 3);
        refine(ref, inst.coarseInner, 3, [[0, 0], [1, 1], [2, 2]], innerArr, false);
        domeCap(ref, innerArr, dome);
        copyRims(pos, inst.shell, ref.cols, 3);
      }
    } else {
      pos.set(inst.coarse);
    }
    inst.mesh.updateVerticesData("position", pos, false, false);
    var needNormals = inst.materialSpec.type === "field" ? inst.materialSpec.lighting !== "none" : inst.needsNormals;
    if (needNormals) {
      computeNormals(pos, inst.indices, inst.normals);
      inst.mesh.updateVerticesData("normal", inst.normals, false, false);
    }
    if (inst.fieldValues) {
      var fv = this.fieldFor(inst, f);
      if (inst.lastFieldKey !== fv) {
        inst.lastFieldKey = fv;
        inst.mesh.updateVerticesData("fieldValue", fv.value, false, false);
        inst.mesh.updateVerticesData("fieldDim", fv.dim, false, false);
        inst.mesh.updateVerticesData("fieldClip", fv.clip, false, false);
      }
    }
    inst.mesh.refreshBoundingInfo();
    for (var i = 0; i < inst.lines.length; i++) this.updateLines(inst.lines[i], pos);
  };

  // ---- views, camera ----------------------------------------------------------------

  FieldKit.prototype.finalize = function () {
    var opts = this.options || {};
    var cam = opts.camera || {};
    var camera = this.camera;
    if (cam.fov_deg != null) camera.fov = num(cam.fov_deg, 34) * Math.PI / 180;
    if (cam.near != null) camera.minZ = num(cam.near, 0.1);
    if (cam.far != null) camera.maxZ = num(cam.far, 5000);
    this.presets = cam.presets || {};
    this.cameraSpec = cam;
    var presetName = this.state.preset || cam.preset;
    if (presetName && this.presets[presetName]) {
      this.applyPreset(presetName, false);
    } else if (cam.target || cam.direction) {
      this.setPose({
        target: cam.target, direction: cam.direction || [0, 0, 1], up: cam.up || [0, 1, 0], distance: cam.distance
      }, false);
    }
    this.layoutViews();
    this.buildOverlays();
    this.updateAll(true);
    this.lastFrameTime = null;
  };

  FieldKit.prototype.defaultTarget = function () {
    var cam = this.cameraSpec || {};
    if (Array.isArray(cam.target)) return cam.target;
    var t = this.camera.target;
    return [t.x, t.y, t.z];
  };

  /** Pose: direction (target → camera), up, distance, target. Correct roll for any up. */
  FieldKit.prototype.setPose = function (pose, animate) {
    var BABYLON = this.BABYLON, camera = this.camera;
    var target = pose.target || this.defaultTarget();
    var dir = new BABYLON.Vector3(pose.direction[0], pose.direction[1], pose.direction[2]).normalize();
    var up = new BABYLON.Vector3(pose.up[0], pose.up[1], pose.up[2]);
    up = up.subtract(dir.scale(BABYLON.Vector3.Dot(up, dir)));
    if (up.length() < 1e-6) up = Math.abs(dir.y) < 0.9 ? new BABYLON.Vector3(0, 1, 0) : new BABYLON.Vector3(1, 0, 0);
    up.normalize();
    var distance = pose.distance != null ? num(pose.distance, camera.radius) : (this.cameraSpec && this.cameraSpec.distance != null ? num(this.cameraSpec.distance, camera.radius) : camera.radius);
    var to = { target: BABYLON.Vector3.FromArray(target), dir: dir, up: up, distance: distance };
    var ms = this.cameraSpec && this.cameraSpec.tween_ms != null ? num(this.cameraSpec.tween_ms, 800) : 800;
    if (animate && ms > 0) {
      var cur = this.currentPose();
      this.tween = { from: cur, to: to, t0: performance.now(), ms: ms };
    } else {
      this.tween = null;
      this.applyPoseNow(to);
    }
  };

  FieldKit.prototype.currentPose = function () {
    var camera = this.camera, BABYLON = this.BABYLON;
    var target = camera.target.clone();
    var pos = camera.position.clone();
    var off = pos.subtract(target);
    var distance = off.length();
    return { target: target, dir: off.scale(1 / Math.max(distance, 1e-9)), up: camera.upVector.clone().normalize(), distance: distance };
  };

  FieldKit.prototype.applyPoseNow = function (pose) {
    var camera = this.camera;
    camera.upVector = pose.up.clone();
    camera.setTarget(pose.target.clone());
    camera.setPosition(pose.target.add(pose.dir.scale(pose.distance)));
    camera.radius = pose.distance;
    if (camera.lowerRadiusLimit != null && camera.lowerRadiusLimit > pose.distance) camera.lowerRadiusLimit = pose.distance * 0.2;
    if (camera.upperRadiusLimit != null && camera.upperRadiusLimit < pose.distance) camera.upperRadiusLimit = pose.distance * 20;
    camera.inertialAlphaOffset = 0;
    camera.inertialBetaOffset = 0;
    camera.inertialRadiusOffset = 0;
  };

  FieldKit.prototype.advanceTween = function (now) {
    var tw = this.tween;
    if (!tw) return;
    var BABYLON = this.BABYLON;
    var raw = Math.min(1, (now - tw.t0) / Math.max(1, tw.ms));
    var e = raw < 0.5 ? 4 * raw * raw * raw : 1 - Math.pow(-2 * raw + 2, 3) / 2;
    // the direction swings round the target on the sphere (slerp), not through it
    var dot = Math.max(-1, Math.min(1, BABYLON.Vector3.Dot(tw.from.dir, tw.to.dir)));
    var dir;
    if (dot > 0.9995) {
      dir = BABYLON.Vector3.Lerp(tw.from.dir, tw.to.dir, e).normalize();
    } else {
      var axis = BABYLON.Vector3.Cross(tw.from.dir, tw.to.dir);
      if (axis.length() < 1e-6) axis = tw.from.up.clone();
      axis.normalize();
      var q = BABYLON.Quaternion.RotationAxis(axis, Math.acos(dot) * e);
      dir = tw.from.dir.applyRotationQuaternion(q).normalize();
    }
    var up = BABYLON.Vector3.Lerp(tw.from.up, tw.to.up, e);
    up = up.subtract(dir.scale(BABYLON.Vector3.Dot(up, dir)));
    if (up.length() < 1e-6) up = tw.to.up.clone();
    up.normalize();
    this.applyPoseNow({
      target: BABYLON.Vector3.Lerp(tw.from.target, tw.to.target, e),
      dir: dir, up: up, distance: tw.from.distance + (tw.to.distance - tw.from.distance) * e
    });
    if (raw >= 1) this.tween = null;
  };

  FieldKit.prototype.applyPreset = function (name, animate) {
    var preset = this.presets && this.presets[name];
    if (!preset) return false;
    this.setPose({
      target: preset.target, direction: preset.direction, up: preset.up || [0, 1, 0], distance: preset.distance
    }, animate);
    this.state.preset = name;
    this.host.emit("preset", { preset: name });
    this.refreshPresetButtons();
    return true;
  };

  FieldKit.prototype.layoutViews = function () {
    var BABYLON = this.BABYLON, scene = this.scene, camera = this.camera;
    this.viewCameras.forEach(function (vc) { vc.camera.dispose(); });
    this.viewCameras = [];
    if (!this.views.length) {
      scene.activeCameras = [];
      scene.activeCamera = camera;
      var r0 = this.reserveFraction();
      camera.viewport = new BABYLON.Viewport(0, r0, 1, 1 - r0);
      return;
    }
    var names = this.state.layout.filter(function (n) { return this.views.some(function (v) { return v.name === n; }); }, this);
    if (!names.length) names = [this.views[0].name];
    var count = names.length;
    var gapPx = this.options.layout && this.options.layout.gap_px != null ? num(this.options.layout.gap_px, 2) : 2;
    var widthPx = Math.max(1, this.engine.getRenderWidth() * this.engine.getHardwareScalingLevel());
    var gap = count > 1 ? gapPx / widthPx : 0;
    var w = (1 - gap * (count - 1)) / count;
    var reserve = this.reserveFraction();
    var cams = [];
    names.forEach(function (name, i) {
      var view = this.views.find(function (v) { return v.name === name; });
      var vc = new BABYLON.ArcRotateCamera("fk-view-" + name, camera.alpha, camera.beta, camera.radius, camera.target.clone(), scene);
      vc.layerMask = 1 << view.index;
      vc.viewport = new BABYLON.Viewport(i * (w + gap), reserve, w, 1 - reserve);
      this.syncViewCamera(vc);
      this.viewCameras.push({ camera: vc, view: view, index: i, x: i * (w + gap), w: w });
      cams.push(vc);
    }, this);
    scene.activeCameras = cams;
    scene.cameraToUseForPointers = camera;
  };

  FieldKit.prototype.reserveFraction = function () {
    var h = this.transportHeight || 0;
    var total = this.host.container.clientHeight || this.engine.getRenderHeight();
    return h > 0 && total > 0 ? Math.min(0.5, h / total) : 0;
  };

  FieldKit.prototype.syncViewCamera = function (vc) {
    var m = this.camera;
    if (!vc.upVector.equalsWithEpsilon(m.upVector, 1e-9)) vc.upVector = m.upVector.clone();
    vc.target.copyFrom(m.target);
    vc.alpha = m.alpha;
    vc.beta = m.beta;
    vc.radius = m.radius;
    vc.fov = m.fov;
    vc.minZ = m.minZ;
    vc.maxZ = m.maxZ;
    vc.targetScreenOffset.copyFrom(m.targetScreenOffset);
    vc.inertialAlphaOffset = 0;
    vc.inertialBetaOffset = 0;
    vc.inertialRadiusOffset = 0;
  };

  // ---- overlays: view labels, legends, transport, preset bar ---------------------------

  FieldKit.prototype.clearOverlays = function () {
    this.overlays.forEach(function (o) { if (o.parentNode) o.parentNode.removeChild(o); });
    this.overlays = [];
    this.transport = null;
    this.transportHeight = 0;
    this.presetButtons = null;
  };

  FieldKit.prototype.addOverlay = function (node) {
    this.host.container.appendChild(node);
    this.overlays.push(node);
    return node;
  };

  FieldKit.prototype.theme = function () {
    var pb = this.options.playback || {};
    var tr = pb.transport && typeof pb.transport === "object" ? pb.transport : {};
    return assign({}, DEFAULT_TRANSPORT_THEME, this.options.theme || {}, tr.theme || {});
  };

  FieldKit.prototype.buildOverlays = function () {
    this.clearOverlays();
    var pb = this.options.playback;
    var showTransport = pb && pb.transport !== false && (pb.transport != null || this.state.nPhases > 1);
    if (showTransport) this.buildTransport();
    var cam = this.cameraSpec || {};
    if (cam.show_presets && this.presets && Object.keys(this.presets).length) this.buildPresetBar();
    this.buildViewLabels();
    if (this.transport || this.views.length) this.layoutViews();
  };

  FieldKit.prototype.buildViewLabels = function () {
    var th = this.theme();
    var reserve = this.reserveFraction();
    this.viewCameras.forEach(function (vc) {
      var view = vc.view;
      if (view.label) {
        var lab = el("div", "position:absolute;top:6px;z-index:6;pointer-events:none;font:" + th.font +
          ";color:" + th.muted + ";letter-spacing:0.04em;text-transform:uppercase;font-size:11px;", view.label);
        lab.style.left = "calc(" + (vc.x * 100) + "% + 8px)";
        this.addOverlay(lab);
      }
      if (view.legend) {
        var lg = this.legendNode(view.legend, th);
        lg.style.left = "calc(" + (vc.x * 100) + "% + 6px)";
        lg.style.width = "calc(" + (vc.w * 100) + "% - 12px)";
        lg.style.bottom = "calc(" + (reserve * 100) + "% + 6px)";
        this.addOverlay(lg);
      }
    }, this);
  };

  FieldKit.prototype.legendNode = function (legend, th) {
    var box = el("div", "position:absolute;z-index:6;pointer-events:none;font:" + th.font + ";font-size:10px;color:" + th.muted +
      ";display:flex;flex-direction:column;gap:2px;text-shadow:0 1px 2px rgba(0,0,0,0.6);");
    if (legend.title) box.appendChild(el("div", "opacity:0.85", legend.title));
    if (legend.type === "bands" && Array.isArray(legend.bands)) {
      var row = el("div", "display:flex;flex-wrap:wrap;gap:2px 8px;");
      legend.bands.forEach(function (b) {
        var item = el("span", "display:inline-flex;align-items:center;gap:3px;white-space:nowrap;");
        item.appendChild(el("span", "width:8px;height:8px;border-radius:2px;display:inline-block;background:" + b.color));
        item.appendChild(document.createTextNode(b.label == null ? "" : String(b.label)));
        row.appendChild(item);
      });
      box.appendChild(row);
    } else if (Array.isArray(legend.ramp)) {
      box.appendChild(el("div", "height:7px;border-radius:2px;background:linear-gradient(to right," + legend.ramp.join(",") + ")"));
      var labels = el("div", "display:flex;justify-content:space-between;");
      labels.appendChild(el("span", "", legend.lo == null ? "" : String(legend.lo)));
      if (legend.mid != null) labels.appendChild(el("span", "", String(legend.mid)));
      labels.appendChild(el("span", "", legend.hi == null ? "" : String(legend.hi)));
      box.appendChild(labels);
    }
    if (legend.caption) box.appendChild(el("div", "opacity:0.75", legend.caption));
    return box;
  };

  FieldKit.prototype.buildPresetBar = function () {
    var th = this.theme();
    var self = this;
    var bar = el("div", "position:absolute;top:6px;right:6px;z-index:8;display:flex;flex-wrap:wrap;gap:2px;background:" + th.background +
      ";border:1px solid " + th.border + ";border-radius:" + th.radius + ";padding:2px;font:" + th.font + ";");
    this.presetButtons = {};
    Object.keys(this.presets).forEach(function (name) {
      var p = self.presets[name];
      var b = el("button", "background:transparent;border:0;color:" + th.color + ";font:" + th.font + ";font-size:11px;padding:2px 6px;border-radius:4px;cursor:pointer;", p.label || name);
      b.title = p.hint || name;
      b.addEventListener("click", function () { self.applyPreset(name, true); });
      bar.appendChild(b);
      self.presetButtons[name] = b;
    });
    this.addOverlay(bar);
    this.refreshPresetButtons();
  };

  FieldKit.prototype.refreshPresetButtons = function () {
    if (!this.presetButtons) return;
    var th = this.theme(), cur = this.state.preset;
    for (var k in this.presetButtons) {
      var b = this.presetButtons[k];
      b.style.background = k === cur ? th.track : "transparent";
      b.style.color = k === cur ? th.accent : th.color;
    }
  };

  FieldKit.prototype.buildTransport = function () {
    var th = this.theme();
    var self = this, st = this.state;
    var pb = this.options.playback || {};
    var tr = pb.transport && typeof pb.transport === "object" ? pb.transport : {};
    var bar = el("div", "position:absolute;left:0;right:0;bottom:0;z-index:9;display:flex;align-items:center;gap:6px;padding:5px 8px;" +
      "box-sizing:border-box;background:" + th.background + ";border-top:1px solid " + th.border + ";font:" + th.font + ";color:" + th.color + ";user-select:none;");
    if (tr.position === "top") { bar.style.top = "0"; bar.style.bottom = "auto"; bar.style.borderTop = "0"; bar.style.borderBottom = "1px solid " + th.border; }
    var btnStyle = "background:" + th.track + ";border:1px solid " + th.border + ";color:" + th.color + ";font:" + th.font +
      ";font-size:11px;padding:2px 8px;border-radius:4px;cursor:pointer;line-height:16px;";
    var play = el("button", btnStyle + "min-width:30px;", "▶");
    play.setAttribute("aria-label", "Play or pause");
    play.addEventListener("click", function () { self.setPlaying(!st.playing); });
    bar.appendChild(play);
    var markButtons = [];
    st.marks.forEach(function (m) {
      var b = el("button", btnStyle, m.label);
      b.addEventListener("click", function () { self.setPlaying(false); self.setPhase(m.at); });
      bar.appendChild(b);
      markButtons.push({ mark: m, button: b });
    });
    var track = el("div", "position:relative;flex:1;height:18px;cursor:pointer;touch-action:none;min-width:40px;");
    track.tabIndex = 0;
    track.setAttribute("role", "slider");
    track.setAttribute("aria-label", "Phase of the cycle");
    var rail = el("div", "position:absolute;left:0;right:0;top:8px;height:3px;border-radius:2px;background:" + th.track + ";");
    track.appendChild(rail);
    var n = st.nPhases;
    function x(f) { return Math.max(0, Math.min(100, ((f + 0.5) / n) * 100)) + "%"; }
    st.marks.forEach(function (m) {
      track.appendChild(el("div", "position:absolute;top:3px;width:1px;height:13px;background:" + th.muted + ";left:" + x(m.at)));
      var lab = el("div", "position:absolute;top:-7px;transform:translateX(-50%);font-size:9px;color:" + th.muted + ";left:" + x(m.at), m.label);
      track.appendChild(lab);
    });
    var handle = el("div", "position:absolute;top:4px;width:10px;height:10px;margin-left:-5px;border-radius:50%;background:" + th.accent + ";box-shadow:0 0 0 2px rgba(0,0,0,0.35);");
    track.appendChild(handle);
    bar.appendChild(track);
    var label = el("span", "min-width:52px;text-align:right;color:" + th.muted + ";font-size:11px;white-space:nowrap;");
    bar.appendChild(label);

    var dragging = false;
    function phaseAt(clientX) {
      var r = track.getBoundingClientRect();
      var f = ((clientX - r.left) / Math.max(1, r.width)) * n - 0.5;
      for (var i = 0; i < st.marks.length; i++) if (Math.abs(f - st.marks[i].at) < 0.9) return st.marks[i].at;
      return Math.max(0, Math.min(n - 1, Math.round(f)));
    }
    track.addEventListener("pointerdown", function (e) {
      if (e.button !== 0) return;
      e.stopPropagation();
      dragging = true;
      self.setPlaying(false);
      try { track.setPointerCapture(e.pointerId); } catch (err) { /* ignore */ }
      self.setPhase(phaseAt(e.clientX));
    });
    track.addEventListener("pointermove", function (e) { if (dragging) self.setPhase(phaseAt(e.clientX)); });
    function up() { dragging = false; }
    track.addEventListener("pointerup", up);
    track.addEventListener("pointercancel", up);
    track.addEventListener("keydown", function (e) {
      if (e.key === "ArrowRight") { e.preventDefault(); self.setPlaying(false); self.setPhase((Math.round(st.phase) + 1) % n); }
      if (e.key === "ArrowLeft") { e.preventDefault(); self.setPlaying(false); self.setPhase((Math.round(st.phase) - 1 + n) % n); }
      if (e.key === " ") { e.preventDefault(); self.setPlaying(!st.playing); }
    });
    this.addOverlay(bar);
    this.transport = { bar: bar, play: play, handle: handle, label: label, track: track, markButtons: markButtons, x: x, theme: th };
    this.transportHeight = tr.overlay ? 0 : bar.offsetHeight || 30;
    this.refreshTransport();
  };

  FieldKit.prototype.refreshTransport = function () {
    var tp = this.transport;
    if (!tp) return;
    var st = this.state;
    tp.play.textContent = st.playing ? "❚❚" : "▶";
    tp.handle.style.left = tp.x(st.phase);
    tp.label.textContent = "phase " + (Math.floor(st.phase + 1e-6) + 1) + " / " + st.nPhases;
    tp.track.setAttribute("aria-valuenow", String(Math.floor(st.phase) + 1));
    tp.markButtons.forEach(function (mb) {
      var on = !st.playing && Math.abs(st.phase - mb.mark.at) < 1e-6;
      mb.button.style.color = on ? tp.theme.accent : tp.theme.color;
      mb.button.style.borderColor = on ? tp.theme.accent : tp.theme.border;
    });
  };

  // ---- clock control ----------------------------------------------------------------

  FieldKit.prototype.setPhase = function (phase, silent) {
    var st = this.state;
    var n = st.nPhases;
    var p = num(phase, 0);
    if (st.loop) p = ((p % n) + n) % n; else p = Math.max(0, Math.min(n - 1, p));
    var prevFrame = Math.floor(st.phase);
    st.phase = p;
    this.updateAll(false);
    this.refreshTransport();
    if (!silent) this.host.emit("phase", this.phaseDetail(prevFrame !== Math.floor(p)));
  };

  FieldKit.prototype.phaseDetail = function (frameChanged) {
    var st = this.state;
    return { phase: st.phase, frame: Math.floor(st.phase + 1e-6), n_phases: st.nPhases, playing: !!st.playing, frame_changed: !!frameChanged };
  };

  FieldKit.prototype.setPlaying = function (playing) {
    var st = this.state;
    playing = !!playing;
    if (st.playing === playing) return;
    st.playing = playing;
    this.lastFrameTime = null;
    if (!playing) {
      // stop on a phase, so ED / ES and the readout are exact
      st.phase = Math.round(st.phase) % st.nPhases;
      this.updateAll(false);
    }
    this.refreshTransport();
    this.host.emit(playing ? "play" : "pause", this.phaseDetail(false));
  };

  FieldKit.prototype.updateAll = function (force) {
    for (var i = 0; i < this.order.length; i++) {
      var entry = this.surfaces[this.order[i]];
      for (var j = 0; j < entry.instances.length; j++) this.updateInstance(entry.instances[j], force);
    }
  };

  /** Called before every frame. */
  FieldKit.prototype.tick = function (now) {
    if (!this.active) return;
    var st = this.state;
    if (this.tween) this.advanceTween(now);
    if (st.playing && st.nPhases > 1) {
      if (this.lastFrameTime != null) {
        var dt = (now - this.lastFrameTime) / 1000;
        var prev = Math.floor(st.phase);
        var next = st.phase + dt * st.fps;
        if (next >= st.nPhases) {
          if (st.loop) next = next % st.nPhases;
          else { next = st.nPhases - 1; st.playing = false; }
        }
        st.phase = next;
        this.updateAll(false);
        this.refreshTransport();
        if (Math.floor(next) !== prev || !st.playing) this.host.emit("phase", this.phaseDetail(true));
        if (!st.playing) this.host.emit("pause", this.phaseDetail(false));
      }
      this.lastFrameTime = now;
    } else {
      this.lastFrameTime = null;
    }
    if (this.viewCameras.length) {
      this.camera.update();
      for (var i = 0; i < this.viewCameras.length; i++) this.syncViewCamera(this.viewCameras[i].camera);
    }
  };

  // ---- visibility and live updates -----------------------------------------------------

  FieldKit.prototype.applyVisibility = function (name) {
    var entry = this.surfaces[name];
    if (!entry) return;
    var hidden = this.state.hidden[name];
    var visible = hidden == null ? entry.primitive.visible !== false : !hidden;
    entry.instances.forEach(function (inst) {
      if (inst.mesh) inst.mesh.isVisible = visible;
      inst.lines.forEach(function (l) { l.mesh.isVisible = visible; });
    });
  };

  FieldKit.prototype.setVisible = function (name, visible) {
    var names = this.matchNames(name);
    names.forEach(function (n) {
      this.state.hidden[n] = !visible;
      this.applyVisibility(n);
    }, this);
    if (names.length) this.host.emit("visibility", { names: names, visible: !!visible });
    return names.length > 0;
  };

  FieldKit.prototype.matchNames = function (name) {
    if (this.surfaces[name]) return [name];
    // a group: every primitive whose `group` is this name
    return this.order.filter(function (n) {
      var p = this.surfaces[n].primitive;
      return p.group === name || (Array.isArray(p.groups) && p.groups.indexOf(name) !== -1);
    }, this);
  };

  FieldKit.prototype.isVisible = function (name) {
    var entry = this.surfaces[name];
    if (!entry) return null;
    var hidden = this.state.hidden[name];
    return hidden == null ? entry.primitive.visible !== false : !hidden;
  };

  /** Swap a field surface's values, ramp, limits or contours without rebuilding the scene. */
  FieldKit.prototype.updateField = function (name, patch) {
    var entry = this.surfaces[name];
    if (!entry) return false;
    patch = patch || {};
    entry.instances.forEach(function (inst) {
      if (!inst.material || !inst.fieldValues) return;
      if (patch.values != null || patch.inner_values != null || patch.dim != null || patch.clip != null) {
        this.setInstanceField(inst, assign({}, inst.fieldSpec, patch.values != null ? { values: patch.values } : {},
          patch.inner_values != null ? { inner_values: patch.inner_values } : {},
          patch.dim != null ? { dim: patch.dim } : {}, patch.clip != null ? { clip: patch.clip } : {}));
      }
      var spec = assign({}, inst.materialSpec);
      ["ramp", "limits", "contours", "contour_color", "contour_strength", "dim_strength", "clip_above", "lighting", "alpha"].forEach(function (k) {
        if (patch[k] !== undefined) spec[k] = patch[k];
      });
      inst.materialSpec = spec;
      this.applyFieldSpec(inst, inst.material, spec);
      inst.dirty = true;
      this.updateInstance(inst, true);
    }, this);
    return true;
  };

  FieldKit.prototype.setViewClock = function (view, clock) {
    this.state.viewClocks[view] = clock == null ? undefined : clock;
    if (clock == null) delete this.state.viewClocks[view];
    this.updateAll(false);
  };

  FieldKit.prototype.setLayout = function (names) {
    this.state.layout = (Array.isArray(names) ? names : [names]).map(String);
    this.clearOverlays();
    this.buildOverlays();
    this.layoutViews();
    this.host.emit("layout", { views: this.state.layout.slice() });
  };

  FieldKit.prototype.onResize = function () {
    if (this.transport) this.transportHeight = this.transport.bar.offsetHeight || this.transportHeight;
    this.layoutViews();
  };

  FieldKit.prototype.dispose = function () {
    this.active = false;
    this.clearOverlays();
    this.viewCameras.forEach(function (vc) { vc.camera.dispose(); });
    this.viewCameras = [];
    if (this.scene && !this.scene.isDisposed) {
      this.scene.activeCameras = [];
      if (this.camera) {
        this.scene.activeCamera = this.camera;
        this.camera.viewport = new this.BABYLON.Viewport(0, 0, 1, 1);
      }
    }
    if (this.camera && this.camera.upVector && !this.camera.isDisposed()) {
      this.camera.upVector = new this.BABYLON.Vector3(0, 1, 0);
    }
    this.surfaces = {};
    this.order = [];
  };

  // ---------------------------------------------------------------------------
  // The host API: one object per widget, alive before the engine boots and after it sleeps
  // ---------------------------------------------------------------------------

  function createApi(getKit, state, container, emitter) {
    function withKit(fn, fallback) {
      var kit = getKit();
      if (kit && kit.active) return fn(kit);
      return typeof fallback === "function" ? fallback() : fallback;
    }
    var api = {
      version: "1",
      element: container,
      /** Current phase (float, 0 … n_phases). */
      getPhase: function () { return state.phase || 0; },
      /** Current integer phase. */
      getFrame: function () { return Math.floor((state.phase || 0) + 1e-6); },
      getPhaseCount: function () { return state.nPhases || 1; },
      getMarks: function () { return (state.marks || []).slice(); },
      setPhase: function (p) {
        return withKit(function (k) { k.setPhase(p); return true; }, function () { state.phase = Number(p) || 0; return true; });
      },
      play: function () { return withKit(function (k) { k.setPlaying(true); return true; }, function () { state.playing = true; return true; }); },
      pause: function () { return withKit(function (k) { k.setPlaying(false); return true; }, function () { state.playing = false; return true; }); },
      toggle: function () { return state.playing ? api.pause() : api.play(); },
      isPlaying: function () { return !!state.playing; },
      jumpTo: function (label) {
        var m = (state.marks || []).find(function (x) { return x.label === label; });
        if (!m) return false;
        api.pause();
        return api.setPhase(m.at);
      },
      setFps: function (fps) { state.fps = Number(fps) || state.fps; return true; },
      /** Show or hide a primitive (by name) or every primitive in a group. */
      setVisible: function (name, visible) {
        return withKit(function (k) { return k.setVisible(name, visible); }, function () {
          state.hidden[name] = !visible; return true;
        });
      },
      isVisible: function (name) { return withKit(function (k) { return k.isVisible(name); }, null); },
      toggleVisible: function (name) { var v = api.isVisible(name); return api.setVisible(name, v === false); },
      listPrimitives: function () { return withKit(function (k) { return k.order.slice(); }, []); },
      getPresets: function () { return withKit(function (k) { return Object.keys(k.presets || {}); }, []); },
      getPreset: function () { return state.preset || null; },
      setPreset: function (name, options) {
        var animate = !(options && options.animate === false);
        return withKit(function (k) { return k.applyPreset(name, animate); }, function () { state.preset = name; return true; });
      },
      /** Pose: { direction, up, distance?, target? }. */
      setCameraPose: function (pose, options) {
        var animate = !(options && options.animate === false);
        return withKit(function (k) { k.state.preset = null; k.setPose(pose, animate); return true; }, false);
      },
      getViews: function () { return withKit(function (k) { return k.views.map(function (v) { return v.name; }); }, []); },
      getLayout: function () { return (state.layout || []).slice(); },
      setLayout: function (names) { return withKit(function (k) { k.setLayout(names); return true; }, function () { state.layout = names; return true; }); },
      /** A view's clock: "live" (the shared clock) or a fixed phase number. */
      setViewClock: function (view, clock) {
        return withKit(function (k) { k.setViewClock(view, clock); return true; }, function () { state.viewClocks[view] = clock; return true; });
      },
      updateField: function (name, patch) { return withKit(function (k) { return k.updateField(name, patch); }, false); },
      snapshot: function () {
        var canvas = container.querySelector("canvas");
        return canvas ? canvas.toDataURL("image/png") : null;
      },
      isReady: function () { return withKit(function () { return true; }, false); },
      on: function (name, fn) { emitter.on(name, fn); return api; },
      off: function (name, fn) { emitter.off(name, fn); return api; },
      once: function (name, fn) {
        function wrap(d) { emitter.off(name, wrap); fn(d); }
        emitter.on(name, wrap);
        return api;
      }
    };
    return api;
  }

  function createEmitter(container) {
    var listeners = {};
    return {
      on: function (name, fn) { (listeners[name] = listeners[name] || []).push(fn); },
      off: function (name, fn) {
        var l = listeners[name];
        if (!l) return;
        var i = l.indexOf(fn);
        if (i !== -1) l.splice(i, 1);
      },
      emit: function (name, detail) {
        (listeners[name] || []).slice().forEach(function (fn) {
          try { fn(detail); } catch (err) { console.error("[Babylonian]", err); }
        });
        try {
          container.dispatchEvent(new CustomEvent("babylonian:" + name, { detail: detail, bubbles: true }));
        } catch (err) { /* old browsers */ }
      }
    };
  }

  /** window.Babylonian: a registry of widget APIs by element id, and a ready hook. */
  function registry() {
    var reg = root.Babylonian = root.Babylonian || {};
    reg.widgets = reg.widgets || {};
    reg._waiters = reg._waiters || [];
    if (!reg.get) {
      reg.get = function (id) {
        if (id == null) {
          var keys = Object.keys(reg.widgets);
          return keys.length ? reg.widgets[keys[0]] : null;
        }
        return reg.widgets[id] || null;
      };
      reg.whenReady = function (id, fn) {
        if (typeof id === "function") { fn = id; id = null; }
        var api = reg.get(id);
        if (api && api.isReady()) { fn(api); return; }
        reg._waiters.push({ id: id, fn: fn });
      };
      reg._ready = function (id, api) {
        var keep = [];
        reg._waiters.forEach(function (w) {
          if (w.id == null || w.id === id) { try { w.fn(api); } catch (err) { console.error(err); } } else keep.push(w);
        });
        reg._waiters = keep;
      };
    }
    return reg;
  }

  /** Optional postMessage bridge: { babylonian: "setPhase", args: [3], id? } in, events out to the parent. */
  function installMessageBridge(api, id, emitter) {
    root.addEventListener("message", function (e) {
      var d = e.data;
      if (!d || typeof d !== "object" || typeof d.babylonian !== "string") return;
      if (d.id && d.id !== id) return;
      var fn = api[d.babylonian];
      if (typeof fn !== "function" || d.babylonian === "on" || d.babylonian === "off") return;
      var result = fn.apply(api, Array.isArray(d.args) ? d.args : []);
      if (d.reply && e.source) {
        try { e.source.postMessage({ babylonianReply: d.reply, result: result }, "*"); } catch (err) { /* ignore */ }
      }
    });
    ["ready", "phase", "play", "pause", "preset", "visibility", "layout"].forEach(function (name) {
      emitter.on(name, function (detail) {
        if (root.parent && root.parent !== root) {
          try { root.parent.postMessage({ babylonianEvent: name, id: id, detail: detail }, "*"); } catch (err) { /* ignore */ }
        }
      });
    });
  }

  root.BabylonianFieldKit = {
    FieldKit: FieldKit,
    createApi: createApi,
    createEmitter: createEmitter,
    registry: registry,
    installMessageBridge: installMessageBridge,
    // pure helpers, exposed for hosts and tests
    ramps: { bandRamp: bandRamp, softBandRamp: softBandRamp, bandEdges: bandEdges, rampColors: rampColors, makeRampCanvas: makeRampCanvas },
    grid: { refinement: refinement, refine: refine, domeCap: domeCap, shellTopology: shellTopology, quadEdges: quadEdges, catmullRom: catmullRom },
    computeNormals: computeNormals,
    decode: { toF32: toF32, toU32: toU32 },
    shaders: { FIELD_VS: FIELD_VS, FIELD_FS: FIELD_FS, SURFACE_VS: SURFACE_VS, SURFACE_FS: SURFACE_FS, LINE_VS: LINE_VS, LINE_FS: LINE_FS },
    DEFAULT_LIGHT_RIG: DEFAULT_LIGHT_RIG,
    DEFAULT_FIELD_LIGHTING: DEFAULT_FIELD_LIGHTING
  };
})(typeof window !== "undefined" ? window : this);
