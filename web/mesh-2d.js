import { blendFace, smoothStep } from './avatar-motion.js';

const vertexSource = `#version 300 es
in vec2 aPoint;
in vec2 aUV;
in vec2 aLeftView;
in vec2 aRightView;
uniform vec2 uSize;
uniform vec2 uOffset;
uniform vec4 uPose;    // yaw, pitch, roll, breath
uniform vec4 uDetail;  // left hair, right hair, bangs, jaw
uniform vec3 uHead;    // horizontal and vertical pivots, short-hair weight
uniform vec2 uNeckJoin;
uniform vec2 uBrow;    // eyebrow lift and tilt
uniform vec4 uEyeLeft;
uniform vec4 uEyeRight;
uniform vec3 uEyePose; // gaze x, gaze y, openness
uniform int uPart;
uniform highp vec4 uView;    // direction, blend, reference width and height
out vec2 vUV;
out vec2 vViewUV;

vec2 eyeWarp(vec2 point, vec4 eye) {
  vec2 offset = point - eye.xy;
  vec2 normalized = abs(offset) / max(eye.zw, vec2(1.));
  float lid = (1. - smoothstep(.58, 1., normalized.x)) * (1. - smoothstep(.48, 1., normalized.y));
  float iris = (1. - smoothstep(.2, .72, normalized.x)) * (1. - smoothstep(.28, .78, normalized.y));
  point.y += lid * ((uEyePose.z - 1.) * offset.y + (1. - uEyePose.z) * 3.);
  point += iris * min(1., uEyePose.z) * vec2(uEyePose.x * 13., -uEyePose.y * 9.);
  return point;
}

vec2 head(vec2 point) {
  vec2 local = point - uHead.xy;
  float center = 1. - smoothstep(0., 320., abs(local.x));
  float jaw = center * smoothstep(40., 145., local.y);
  float fringe = (1. - smoothstep(125., 230., abs(local.x)))
    * smoothstep(70., 250., point.y) * (1. - smoothstep(345., 460., point.y));
  float angle = uPose.x * .46;
  float nose = (1. - smoothstep(0., 92., abs(local.x)))
    * (1. - smoothstep(15., 105., abs(local.y - 66.)));
  float cheek = (1. - smoothstep(50., 244., abs(local.x)))
    * (1. - smoothstep(130., 275., abs(local.y - 25.)));
  float depth = 93. * cheek + 70. * nose;
  // Pitch the curved portrait around the ear-level pivot. Front-facing
  // features travel farther than the jaw, while the neck overlap stays pinned.
  float neckWeight = 1. - smoothstep(uNeckJoin.x, uNeckJoin.y, point.y);
  float dome = (1. - smoothstep(120., 325., abs(local.x)))
    * (1. - smoothstep(100., 460., abs(local.y + 35.)));
  float pitchDepth = depth * .58 + 28. * dome + 10. * jaw;
  float pitch = clamp(uPose.y, -.65, 1.) * .39;
  float pitchCos = cos(pitch);
  float pitchSin = sin(pitch);
  float pitchDepthChange = (pitchCos - 1.) * pitchDepth - pitchSin * local.y;
  local.x *= 1. + clamp(pitchDepthChange / 2100., -.095, .095) * neckWeight;
  local.y += ((pitchCos - 1.) * local.y + pitchSin * pitchDepth) * neckWeight;
  float rotatedDepth = local.x * sin(angle) + depth * cos(angle);
  float perspective = 1. + clamp(rotatedDepth / 1900., -.12, .12) * abs(uPose.x);
  local.x = (local.x * cos(angle) + (depth - 20.) * sin(angle)) * perspective;
  local.x += uPose.x * 18. + uDetail.z * 17. * fringe;
  local.y *= perspective;
  float brow = max(0., 1. - abs(local.y + 73.) / 66.)
    * smoothstep(35., 75., abs(local.x)) * (1. - smoothstep(120., 180., abs(local.x)));
  local.y += uPose.x * local.x * .045 + uDetail.w * 7. * jaw
    - brow * (uBrow.x * 13. + uBrow.y * (abs(local.x) - 93.) * .21);
  local.x += uHead.z * smoothstep(230., 330., abs(local.x)) * smoothstep(50., 225., local.y)
    * (local.x < 0. ? uDetail.x : uDetail.y) * 24.;
  float a = uPose.z * .075;
  return uHead.xy - vec2(0., uPose.w * 4.) +
    mat2(cos(a), sin(a), -sin(a), cos(a)) * local;
}

void main() {
  vec2 p = aPoint;
  vViewUV = vec2(0.);
  if (uPart == 3) {
    p = head(eyeWarp(eyeWarp(p, uEyeLeft), uEyeRight));
    vec2 target = uView.x < 0. ? aLeftView : aRightView;
    p += (target - aPoint) * uView.y;
    vViewUV = target / uView.zw;
  } else if (uPart == 2) {
    float neck = 1. - smoothstep(575., 825., p.y);
    float chest = smoothstep(590., 775., p.y) * (1. - smoothstep(875., 1229., p.y));
    p.x += uPose.x * 19. * neck + (p.x - uHead.x) * uPose.w * chest * .04;
    p.y -= uPose.w * (5. * neck + 12. * chest);
  } else {
    vec2 root = vec2(uPart == 0 ? 366. : 914., 171.);
    float t = clamp((p.y - root.y) / 1058., 0., 1.);
    float bend = uPart == 0 ? uDetail.x : uDetail.y;
    p += head(root) - root;
    p.x += t * t * bend * 95. + sin(t * 3.14) * bend * 22.;
    p.y += t * bend * (p.x - root.x) * .12 + t * uPose.w * 9.;
  }
  vec2 ndc = (p + uOffset) / uSize * 2. - 1.;
  gl_Position = vec4(ndc.x, -ndc.y, 0., 1.);
  vUV = aUV;
}`;

const fragmentSource = `#version 300 es
precision mediump float;
uniform sampler2D uArtwork;
uniform sampler2D uViewArtwork;
uniform highp vec4 uView;
in vec2 vUV;
in vec2 vViewUV;
out vec4 color;
void main() {
  color = texture(uArtwork, vUV);
  if (uView.y > 0.) color = mix(color, texture(uViewArtwork, vViewUV), uView.y);
}`;

function compile(gl, type, source) {
  const shader = gl.createShader(type);
  gl.shaderSource(shader, source);
  gl.compileShader(shader);
  if (!gl.getShaderParameter(shader, gl.COMPILE_STATUS)) throw Error(gl.getShaderInfoLog(shader));
  return shader;
}

export function createMeshRenderer({ width, height, parts, updateFace, head = [645, 470, 0], neckJoin = [550, 640], eyes = [], views }) {
  const padding = 62;
  const surface = document.createElement('canvas');
  const gl = surface.getContext('webgl2', { alpha: true, antialias: true });
  if (!gl) throw Error('当前浏览器无法启动 2D 网格渲染，请确认 WebGL 2 可用');
  const program = gl.createProgram();
  gl.attachShader(program, compile(gl, gl.VERTEX_SHADER, vertexSource));
  gl.attachShader(program, compile(gl, gl.FRAGMENT_SHADER, fragmentSource));
  gl.linkProgram(program);
  if (!gl.getProgramParameter(program, gl.LINK_STATUS)) throw Error(gl.getProgramInfoLog(program));
  gl.useProgram(program);
  gl.enable(gl.BLEND);
  gl.blendFunc(gl.ONE, gl.ONE_MINUS_SRC_ALPHA);
  gl.pixelStorei(gl.UNPACK_PREMULTIPLY_ALPHA_WEBGL, true);
  gl.clearColor(0, 0, 0, 0);
  const attributes = ['aPoint', 'aUV', 'aLeftView', 'aRightView'].map(name => gl.getAttribLocation(program, name));
  const uniforms = Object.fromEntries(['uSize', 'uOffset', 'uPose', 'uDetail', 'uPart', 'uHead',
    'uNeckJoin', 'uBrow', 'uEyeLeft', 'uEyeRight', 'uEyePose', 'uView'].map(name => [name, gl.getUniformLocation(program, name)]));
  const rigWidth = width + padding * 2, rigHeight = height + padding;
  gl.uniform2f(uniforms.uSize, rigWidth, rigHeight);
  gl.uniform2f(uniforms.uOffset, padding, padding / 2);
  gl.uniform3fv(uniforms.uHead, head);
  gl.uniform2fv(uniforms.uNeckJoin, neckJoin);
  gl.uniform4fv(uniforms.uEyeLeft, eyes[0] ?? [0, 0, 0, 0]);
  gl.uniform4fv(uniforms.uEyeRight, eyes[1] ?? [0, 0, 0, 0]);
  gl.uniform1i(gl.getUniformLocation(program, 'uViewArtwork'), 1);
  const sideTextures = views?.map(view => createTexture(view.canvas));
  const meshes = parts.map((part, index) => makeMesh(part, part.kind ?? index));
  const debug = gl.getExtension('WEBGL_debug_renderer_info');
  const renderer = {
    renderer: `WebGL2 2D mesh / ${gl.getParameter(debug ? debug.UNMASKED_RENDERER_WEBGL : gl.RENDERER)}`,
    vendor: gl.getParameter(debug ? debug.UNMASKED_VENDOR_WEBGL : gl.VENDOR),
    webgl_version: gl.getParameter(gl.VERSION),
  };

  function makeMesh({ canvas, x, y }, kind) {
    const cols = kind === 3 ? 68 : 12, rows = kind === 3 ? 68 : 16;
    const vertices = [], indices = [];
    for (let row = 0; row <= rows; row++) {
      for (let col = 0; col <= cols; col++) {
        const u = col / cols, v = row / rows;
        const px = x + u * canvas.width, py = y + v * canvas.height;
        const point = [px, py];
        const [left, right] = kind === 3 && views ? views.map(view => view.mapPoint(px, py)) : [point, point];
        vertices.push(px, py, u, v, ...left, ...right);
        if (col === cols || row === rows) continue;
        const i = row * (cols + 1) + col, below = i + cols + 1;
        indices.push(i, below, i + 1, i + 1, below, below + 1);
      }
    }
    const vao = gl.createVertexArray();
    gl.bindVertexArray(vao);
    gl.bindBuffer(gl.ARRAY_BUFFER, gl.createBuffer());
    gl.bufferData(gl.ARRAY_BUFFER, new Float32Array(vertices), gl.STATIC_DRAW);
    attributes.forEach((location, index) => {
      gl.enableVertexAttribArray(location);
      gl.vertexAttribPointer(location, 2, gl.FLOAT, false, 32, index * 8);
    });
    gl.bindBuffer(gl.ELEMENT_ARRAY_BUFFER, gl.createBuffer());
    gl.bufferData(gl.ELEMENT_ARRAY_BUFFER, new Uint16Array(indices), gl.STATIC_DRAW);
    return { vao, canvas, texture: createTexture(canvas), count: indices.length, kind };
  }

  function createTexture(canvas) {
    const texture = gl.createTexture();
    gl.bindTexture(gl.TEXTURE_2D, texture);
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MIN_FILTER, gl.LINEAR);
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MAG_FILTER, gl.LINEAR);
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_S, gl.CLAMP_TO_EDGE);
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_T, gl.CLAMP_TO_EDGE);
    gl.texImage2D(gl.TEXTURE_2D, 0, gl.RGBA, gl.RGBA, gl.UNSIGNED_BYTE, canvas);
    return texture;
  }

  function render(ctx, p, scale) {
    const w = Math.max(1, Math.round(rigWidth * scale)), h = Math.max(1, Math.round(rigHeight * scale));
    if (surface.width !== w || surface.height !== h) {
      surface.width = w;
      surface.height = h;
      gl.viewport(0, 0, w, h);
    }
    gl.clear(gl.COLOR_BUFFER_BIT);
    gl.uniform4f(uniforms.uPose, views ? 0 : p.yaw, p.pitch, p.roll, p.breath);
    gl.uniform4f(uniforms.uDetail, p.hairLeft, p.hairRight, p.fringe, p.mouth);
    gl.uniform2f(uniforms.uBrow, p.browLift, p.browTilt);
    const nod = Math.max(0, Math.min(1, p.pitch));
    gl.uniform3f(uniforms.uEyePose, p.gazeX, p.gazeY - .18 * nod,
      Math.max(.035, Math.min(1.25, p.eye * (1 - p.blink) * (1 - .08 * nod))));
    const pose = blendFace(p);
    const weight = views ? smoothStep(.015, .99, Math.abs(p.yaw)) : 0;
    const side = p.yaw < 0 ? 0 : 1;
    const faceChanged = updateFace(pose);
    for (const mesh of meshes) {
      const isFace = mesh.kind === 3;
      const sideView = isFace && weight > 0 ? views[side] : null;
      gl.uniform4f(uniforms.uView, p.yaw, isFace ? weight : 0, mesh.canvas.width, mesh.canvas.height);
      gl.uniform1i(uniforms.uPart, mesh.kind);
      gl.bindVertexArray(mesh.vao);
      gl.activeTexture(gl.TEXTURE0);
      gl.bindTexture(gl.TEXTURE_2D, mesh.texture);
      if (isFace && faceChanged) gl.texSubImage2D(gl.TEXTURE_2D, 0, 0, 0, gl.RGBA, gl.UNSIGNED_BYTE, mesh.canvas);
      gl.activeTexture(gl.TEXTURE1);
      gl.bindTexture(gl.TEXTURE_2D, sideView ? sideTextures[side] : mesh.texture);
      if (sideView?.updateFace(pose)) gl.texSubImage2D(gl.TEXTURE_2D, 0, 0, 0, gl.RGBA, gl.UNSIGNED_BYTE, sideView.canvas);
      gl.drawElements(gl.TRIANGLES, mesh.count, gl.UNSIGNED_SHORT, 0);
    }
    gl.activeTexture(gl.TEXTURE0);
    ctx.drawImage(surface, 0, 0, rigWidth, rigHeight);
  }
  return { width: rigWidth, height: rigHeight, render, renderer };
}
