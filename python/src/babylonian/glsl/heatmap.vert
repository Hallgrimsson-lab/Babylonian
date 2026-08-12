// Unified heatmap vertex shader.
//
// Reads a pre-computed scalar from normal.x (CPU encodes signed projection,
// unsigned magnitude, or any other per-vertex metric into that channel).
// Maps the scalar through [diffMin, diffMax] -> [0, 1] for colorRamp lookup.
//
// When useLighting > 0.5, computes a simple hemispheric light term from the
// vertex normal and passes it to the fragment shader.

precision highp float;

attribute vec3 position;
attribute vec3 normal;

uniform mat4 worldViewProjection;
uniform float diffMin;
uniform float diffMax;
uniform float useLighting;   // 0.0 = unlit (default), 1.0 = lit

varying float vRampT;
varying float vLight;

void main(void) {
  float val = normal.x;
  float diffSpan = max(diffMax - diffMin, 0.000001);
  vRampT = clamp((val - diffMin) / diffSpan, 0.0, 1.0);

  if (useLighting > 0.5) {
    vec3 n = normalize(normal);
    vLight = 0.4 + 0.6 * abs(dot(n, normalize(vec3(0.35, 0.8, 0.45))));
  } else {
    vLight = 1.0;
  }

  gl_Position = worldViewProjection * vec4(position, 1.0);
}
