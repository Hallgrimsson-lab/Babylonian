// Unified heatmap fragment shader.
//
// Samples the colorRamp texture at the interpolated ramp position vRampT,
// then modulates by vLight (1.0 when unlit, hemispheric term when lit).

precision highp float;

uniform float alpha;
uniform sampler2D colorRamp;

varying float vRampT;
varying float vLight;

void main(void) {
  vec3 vColor = texture2D(colorRamp, vec2(vRampT, 0.5)).rgb;
  gl_FragColor = vec4(vColor * vLight, alpha);
}
