/* ELAB-Flow official site · interactive 3D signal-flow particle field.
   Hand-written WebGL 1.0, no library, no textures, no network requests.
   Layers: far dust, flowing signal ribbons with links, orbital ring dust,
   foreground bokeh and data packets with trails. The cursor works as a signal
   probe: nearby particles deflect and surge along the flow while packets
   brighten, a rotating hex lock frame with vertex nodes and an inner counter
   triangle follows the pointer, and a tap sends out two counter-rotating hex
   pulse waves. Colors follow the emerald / teal brand and the light theme
   switch on <html class="light">. */
(function () {
  'use strict';

  var canvas = document.getElementById('elabCanvas');
  var docEl = document.documentElement;
  if (!canvas) {
    return;
  }

  var reduceMotion = window.matchMedia('(prefers-reduced-motion: reduce)');
  var coarse = window.matchMedia('(pointer: coarse)').matches || window.innerWidth < 820;

  var gl = null;
  var ctxOpts = { alpha: true, antialias: false, depth: false, stencil: false, premultipliedAlpha: false, powerPreference: 'high-performance' };
  try {
    gl = canvas.getContext('webgl', ctxOpts) || canvas.getContext('experimental-webgl', ctxOpts);
  } catch (error) {
    gl = null;
  }
  if (!gl) {
    docEl.classList.add('no-webgl');
    return;
  }
  docEl.classList.add('has-webgl');

  /* ------------------------------------------------------------------ *
   * Scene budget
   * ------------------------------------------------------------------ */
  var FAR = coarse ? 220 : 640;
  var DUST = coarse ? 1500 : 3600;
  var BOKEH = coarse ? 96 : 250;
  var TOTAL = FAR + DUST + BOKEH + 1;
  var FLARE = TOTAL - 1;
  var LINK_MAX = coarse ? 520 : 1400;
  var DPR_CAP = coarse ? 1.35 : 1.55;
  var MAX_PULSES = 4;
  var MAX_PACKETS = coarse ? 10 : 28;
  var MAX_FX_VERTS = 2800;
  var STREAM_COUNT = 6;
  var STREAM_SPEED = 0.038;

  var seed = 20261217;
  function rand() {
    seed = (seed * 1664525 + 1013904223) >>> 0;
    return seed / 4294967296;
  }
  function range(a, b) {
    return a + (b - a) * rand();
  }
  function gauss() {
    var u = 1 - rand();
    var v = rand();
    return Math.sqrt(-2 * Math.log(u)) * Math.cos(6.283185307 * v);
  }

  var home = new Float32Array(TOTAL * 3);
  var pos = new Float32Array(TOTAL * 3);
  var vel = new Float32Array(TOTAL * 3);
  var colBuf = new Float32Array(TOTAL * 4);
  var propBuf = new Float32Array(TOTAL * 2);
  var tint = new Uint8Array(TOTAL);
  var kind = new Uint8Array(TOTAL); /* 0 far dust, 1 ribbon/ring dust, 2 bokeh, 3 flare */
  var baseAlpha = new Float32Array(TOTAL);
  var weight = new Float32Array(TOTAL);
  var phase = new Float32Array(TOTAL);
  var orbit = new Float32Array(TOTAL);

  var streams = [];
  var packets = [];

  var PALETTE = {
    dark: [
      [0.20, 0.86, 0.60],
      [0.66, 0.96, 0.82],
      [0.08, 0.74, 0.74],
      [0.36, 0.90, 1.00],
      [0.88, 1.00, 0.95],
      [0.54, 0.98, 0.76],
      [0.97, 1.00, 0.99]
    ],
    light: [
      [0.03, 0.46, 0.33],
      [0.03, 0.42, 0.36],
      [0.02, 0.40, 0.48],
      [0.04, 0.42, 0.56],
      [0.20, 0.52, 0.36],
      [0.10, 0.50, 0.38],
      [0.34, 0.22, 0.76]
    ]
  };

  /* Six flowing ribbons define the main composition. */
  (function buildStreams() {
    for (var s = 0; s < STREAM_COUNT; s++) {
      streams.push({
        yBase: range(-8.2, 8.2),
        zBase: range(-11.5, 1.5),
        ampY: range(1.0, 3.0),
        ampZ: range(0.8, 2.6),
        freq: range(0.11, 0.22),
        phase: rand() * 6.283185307,
        tintA: [0, 3, 2, 5, 1, 4][s % 6],
        tintB: [2, 0, 4, 1, 3, 5][s % 6]
      });
    }
  })();

  /* ------------------------------------------------------------------ *
   * Build particles
   * ------------------------------------------------------------------ */
  (function buildParticles() {
    var i, i3, x, y, z, t, r, th, u, s, stream;

    /* Far dust: wide, faint backdrop volume. */
    for (i = 0; i < FAR; i++) {
      i3 = i * 3;
      x = range(-28, 28);
      y = range(-15, 15);
      z = range(-28, -7);
      home[i3] = x; home[i3 + 1] = y; home[i3 + 2] = z;
      pos[i3] = x; pos[i3 + 1] = y; pos[i3 + 2] = z;
      u = rand();
      tint[i] = u < 0.34 ? 6 : u < 0.62 ? 4 : u < 0.82 ? 3 : 1;
      kind[i] = 0;
      propBuf[i * 2] = range(0.048, 0.13);
      propBuf[i * 2 + 1] = rand() * 10;
      baseAlpha[i] = range(0.36, 0.68);
      weight[i] = 0.32;
      phase[i] = rand() * 6.283;
      orbit[i] = 0.008 + rand() * 0.012;
    }

    /* Ribbon + ring + scatter dust. */
    for (i = FAR; i < FAR + DUST; i++) {
      i3 = i * 3;
      var mode = rand();
      u = rand();
      if (mode < 0.54) {
        s = Math.floor(rand() * STREAM_COUNT);
        stream = streams[s];
        x = range(-26, 26);
        var wave = x * stream.freq + stream.phase;
        y = stream.yBase + Math.sin(wave) * stream.ampY + gauss() * 0.52;
        z = stream.zBase + Math.cos(wave) * stream.ampZ + gauss() * 0.52;
        tint[i] = rand() < 0.62 ? stream.tintA : (rand() < 0.5 ? stream.tintB : 6);
        orbit[i] = STREAM_SPEED;
      } else if (mode < 0.82) {
        /* tilted orbital ring around the flow core */
        r = 2.2 + Math.pow(rand(), 0.72) * 12.2;
        th = rand() * 6.283185307;
        x = Math.cos(th) * r;
        z = Math.sin(th) * r * 0.88;
        y = gauss() * (0.45 + r * 0.095);
        tint[i] = u < 0.4 ? (rand() < 0.4 ? 0 : 1) : u < 0.68 ? (rand() < 0.45 ? 2 : 3) : u < 0.9 ? (rand() < 0.5 ? 5 : 4) : 6;
        orbit[i] = (0.07 + 0.11 / (0.7 + r * 0.14)) * (rand() < 0.5 ? 1 : -1);
      } else {
        /* scattered halo */
        x = range(-24, 24);
        y = range(-13, 13);
        z = range(-16, 6);
        tint[i] = u < 0.4 ? 0 : u < 0.62 ? 2 : u < 0.82 ? 5 : u < 0.94 ? 3 : 6;
        orbit[i] = (0.012 + rand() * 0.02) * (rand() < 0.5 ? 1 : -1);
      }
      home[i3] = x; home[i3 + 1] = y; home[i3 + 2] = z;
      pos[i3] = x; pos[i3 + 1] = y; pos[i3 + 2] = z;
      kind[i] = 1;
      var px = rand();
      var sz = 0.082 + Math.pow(px, 1.8) * 0.26;
      if (rand() < 0.07) {
        sz = range(0.34, 0.58);
      }
      propBuf[i * 2] = sz;
      propBuf[i * 2 + 1] = rand() * 10;
      baseAlpha[i] = sz > 0.3 ? range(0.86, 1) : range(0.62, 0.96);
      weight[i] = 1;
      phase[i] = rand() * 6.283;
    }

    /* Foreground bokeh. */
    for (i = FAR + DUST; i < FAR + DUST + BOKEH; i++) {
      i3 = i * 3;
      x = range(-16, 16);
      y = range(-9, 9);
      z = range(4.6, 10.8);
      home[i3] = x; home[i3 + 1] = y; home[i3 + 2] = z;
      pos[i3] = x; pos[i3 + 1] = y; pos[i3 + 2] = z;
      u = rand();
      tint[i] = u < 0.42 ? (rand() < 0.5 ? 0 : 1) : u < 0.72 ? (rand() < 0.5 ? 2 : 3) : u < 0.9 ? 5 : 4;
      kind[i] = 2;
      propBuf[i * 2] = range(0.62, 1.78);
      propBuf[i * 2 + 1] = rand() * 10;
      baseAlpha[i] = range(0.18, 0.38);
      weight[i] = 0.34;
      phase[i] = rand() * 6.283;
      orbit[i] = 0.012 * (rand() < 0.5 ? 1 : -1);
    }

    /* Pointer flare. */
    i3 = FLARE * 3;
    home[i3] = 0; home[i3 + 1] = 0; home[i3 + 2] = 0;
    pos[i3] = 0; pos[i3 + 1] = 0; pos[i3 + 2] = 0;
    tint[FLARE] = 6;
    kind[FLARE] = 3;
    propBuf[FLARE * 2] = coarse ? 1.0 : 1.2;
    propBuf[FLARE * 2 + 1] = 0;
    baseAlpha[FLARE] = 0;
    weight[FLARE] = 0;
    phase[FLARE] = 0;
    orbit[FLARE] = 0;

    /* Data packets travelling along the ribbons with glowing trails. */
    for (i = 0; i < MAX_PACKETS; i++) {
      var st = streams[i % STREAM_COUNT];
      var packet = {
        stream: st,
        progress: rand(),
        speed: range(0.09, 0.18) * (rand() < 0.5 ? 1 : -1),
        yOffset: range(-0.5, 0.5),
        zOffset: range(-0.5, 0.5),
        tint: i % 3 === 0 ? 6 : (st.tintA === 0 ? 5 : st.tintA),
        trail: []
      };
      for (t = 0; t < 16; t++) {
        packet.trail.push([0, 0, 0]);
      }
      var first = packetPosition(packet, packet.progress);
      for (t = 0; t < packet.trail.length; t++) {
        packet.trail[t][0] = first[0];
        packet.trail[t][1] = first[1];
        packet.trail[t][2] = first[2];
      }
      packets.push(packet);
    }
  })();

  /* Base point of a packet along its ribbon (before the global Y rotation). */
  function packetPosition(packet, progress) {
    var st = packet.stream;
    var x = -26 + ((progress % 1) + 1) % 1 * 52;
    var wave = x * st.freq + st.phase;
    return [
      x,
      st.yBase + Math.sin(wave) * st.ampY + packet.yOffset,
      st.zBase + Math.cos(wave) * st.ampZ + packet.zOffset
    ];
  }

  /* Rotate a point around Y by angle. */
  function rotatePoint(p, angle, out) {
    var c = Math.cos(angle);
    var s = Math.sin(angle);
    out[0] = p[0] * c - p[2] * s;
    out[1] = p[1];
    out[2] = p[0] * s + p[2] * c;
  }

  /* Proximity links in the dust. */
  var edgeIndices = [];
  (function buildLinks() {
    var a, b, a3, b3, dx, dy, dz, d2, best, bestD;
    for (a = FAR; a < FAR + DUST && edgeIndices.length / 2 < LINK_MAX; a++) {
      a3 = a * 3;
      best = -1;
      bestD = 4.9;
      for (b = a + 1; b < FAR + DUST; b++) {
        b3 = b * 3;
        dx = home[a3] - home[b3];
        dy = home[a3 + 1] - home[b3 + 1];
        dz = home[a3 + 2] - home[b3 + 2];
        d2 = dx * dx + dy * dy + dz * dz;
        if (d2 < bestD) {
          bestD = d2;
          best = b;
        }
      }
      if (best >= 0) {
        edgeIndices.push(a, best);
      }
    }
  })();
  var edgeCount = edgeIndices.length / 2;

  /* ------------------------------------------------------------------ *
   * GL resources
   * ------------------------------------------------------------------ */
  var POINT_VS = [
    'attribute vec3 aPos;',
    'attribute vec4 aColor;',
    'attribute vec2 aProp;',
    'uniform mat4 uViewProj;',
    'uniform vec3 uCam;',
    'uniform float uTime;',
    'uniform float uScale;',
    'uniform float uMaxSize;',
    'uniform float uFade;',
    'uniform float uFogNear;',
    'uniform float uFogFar;',
    'varying vec4 vColor;',
    'void main() {',
    '  gl_Position = uViewProj * vec4(aPos, 1.0);',
    '  float dist = distance(uCam, aPos);',
    '  float px = uScale * aProp.x / max(dist, 0.7);',
    '  gl_PointSize = clamp(px, 1.0, uMaxSize);',
    '  float tw = 0.78 + 0.22 * sin(uTime * (0.5 + fract(aProp.y) * 1.6) + aProp.y * 6.2831853);',
    '  float fog = 1.0 - clamp((dist - uFogNear) / (uFogFar - uFogNear), 0.0, 1.0);',
    '  fog = fog * fog;',
    '  float nearFade = smoothstep(0.9, 3.2, dist);',
    '  vColor = vec4(aColor.rgb, aColor.a * tw * (0.34 + 0.66 * fog) * nearFade * uFade);',
    '}'
  ].join('\n');

  var POINT_FS = [
    'precision mediump float;',
    'varying vec4 vColor;',
    'uniform float uCore;',
    'void main() {',
    '  vec2 d = gl_PointCoord - 0.5;',
    '  float r = length(d) * 2.0;',
    '  if (r > 1.0) discard;',
    '  float halo = pow(1.0 - r, 1.5);',
    '  float core = smoothstep(0.5, 0.0, r);',
    '  vec3 rgb = vColor.rgb + vec3(0.56, 0.68, 0.62) * core * uCore;',
    '  gl_FragColor = vec4(rgb, vColor.a * halo);',
    '}'
  ].join('\n');

  var LINE_VS = [
    'attribute vec3 aPos;',
    'attribute vec3 aColor;',
    'uniform mat4 uViewProj;',
    'uniform vec3 uCam;',
    'uniform vec3 uPointer;',
    'uniform float uLineAlpha;',
    'uniform float uFade;',
    'uniform float uFogNear;',
    'uniform float uFogFar;',
    'varying vec3 vColor;',
    'varying float vAlpha;',
    'void main() {',
    '  gl_Position = uViewProj * vec4(aPos, 1.0);',
    '  float dist = distance(uCam, aPos);',
    '  float fog = 1.0 - clamp((dist - uFogNear) / (uFogFar - uFogNear), 0.0, 1.0);',
    '  fog = fog * fog;',
    '  vec3 pd = aPos - uPointer;',
    '  float boost = 1.0 + 1.9 * exp(-dot(pd, pd) * 0.045);',
    '  vColor = aColor;',
    '  vAlpha = uLineAlpha * (0.34 + 0.66 * fog) * boost * uFade;',
    '}'
  ].join('\n');

  var LINE_FS = [
    'precision mediump float;',
    'varying vec3 vColor;',
    'varying float vAlpha;',
    'void main() {',
    '  gl_FragColor = vec4(vColor, vAlpha);',
    '}'
  ].join('\n');

  var FX_VS = [
    'attribute vec3 aPos;',
    'attribute vec4 aColor;',
    'uniform mat4 uViewProj;',
    'varying vec4 vColor;',
    'void main() {',
    '  gl_Position = uViewProj * vec4(aPos, 1.0);',
    '  vColor = aColor;',
    '}'
  ].join('\n');

  var FX_FS = [
    'precision mediump float;',
    'varying vec4 vColor;',
    'void main() {',
    '  gl_FragColor = vColor;',
    '}'
  ].join('\n');

  var pointProg = null;
  var lineProg = null;
  var fxProg = null;
  var posBuf, colBufGL, propBufGL, edgeBuf, fxBuf;
  var fxData = new Float32Array(MAX_FX_VERTS * 7);
  var fxVertexCount = 0;
  var maxPointSize = 64;

  var FX_COLORS = {
    dark: {
      cyan: [0.36, 0.92, 1.0],
      emerald: [0.22, 0.89, 0.62],
      mint: [0.66, 0.97, 0.82],
      teal: [0.10, 0.76, 0.74],
      white: [0.95, 1.0, 0.97]
    },
    light: {
      cyan: [0.02, 0.44, 0.58],
      emerald: [0.03, 0.50, 0.34],
      mint: [0.12, 0.44, 0.32],
      teal: [0.02, 0.42, 0.42],
      white: [0.16, 0.38, 0.52]
    }
  };

  function compile(type, src) {
    var shader = gl.createShader(type);
    gl.shaderSource(shader, src);
    gl.compileShader(shader);
    if (!gl.getShaderParameter(shader, gl.COMPILE_STATUS)) {
      throw new Error(gl.getShaderInfoLog(shader) || 'shader compile failed');
    }
    return shader;
  }

  function link(vsSrc, fsSrc) {
    var vs = compile(gl.VERTEX_SHADER, vsSrc);
    var fs = compile(gl.FRAGMENT_SHADER, fsSrc);
    var prog = gl.createProgram();
    gl.attachShader(prog, vs);
    gl.attachShader(prog, fs);
    gl.linkProgram(prog);
    gl.deleteShader(vs);
    gl.deleteShader(fs);
    if (!gl.getProgramParameter(prog, gl.LINK_STATUS)) {
      throw new Error(gl.getProgramInfoLog(prog) || 'program link failed');
    }
    return prog;
  }

  function buildProgram(vsSrc, fsSrc, attribs, uniforms) {
    var program = link(vsSrc, fsSrc);
    var result = { program: program, a: {}, u: {} };
    attribs.forEach(function (name) {
      result.a[name] = gl.getAttribLocation(program, name);
    });
    uniforms.forEach(function (name) {
      result.u[name] = gl.getUniformLocation(program, name);
    });
    return result;
  }

  try {
    pointProg = buildProgram(POINT_VS, POINT_FS, ['aPos', 'aColor', 'aProp'], ['uViewProj', 'uCam', 'uTime', 'uScale', 'uMaxSize', 'uFade', 'uFogNear', 'uFogFar', 'uCore']);
    lineProg = buildProgram(LINE_VS, LINE_FS, ['aPos', 'aColor'], ['uViewProj', 'uCam', 'uPointer', 'uLineAlpha', 'uFade', 'uFogNear', 'uFogFar']);
    fxProg = buildProgram(FX_VS, FX_FS, ['aPos', 'aColor'], ['uViewProj']);
  } catch (error) {
    docEl.classList.add('no-webgl');
    docEl.classList.remove('has-webgl');
    canvas.style.display = 'none';
    return;
  }

  function makeBuffer(target, data, usage) {
    var buf = gl.createBuffer();
    gl.bindBuffer(target, buf);
    gl.bufferData(target, data, usage || gl.STATIC_DRAW);
    return buf;
  }

  posBuf = makeBuffer(gl.ARRAY_BUFFER, pos, gl.DYNAMIC_DRAW);
  colBufGL = makeBuffer(gl.ARRAY_BUFFER, colBuf, gl.DYNAMIC_DRAW);
  propBufGL = makeBuffer(gl.ARRAY_BUFFER, propBuf, gl.STATIC_DRAW);
  edgeBuf = makeBuffer(gl.ELEMENT_ARRAY_BUFFER, new Uint16Array(edgeIndices), gl.STATIC_DRAW);
  gl.bindBuffer(gl.ELEMENT_ARRAY_BUFFER, null);
  fxBuf = makeBuffer(gl.ARRAY_BUFFER, fxData, gl.DYNAMIC_DRAW);

  try {
    var sizeRange = gl.getParameter(gl.ALIASED_POINT_SIZE_RANGE);
    if (sizeRange && sizeRange[1]) {
      maxPointSize = Math.min(512, sizeRange[1]);
    }
  } catch (error) {
    maxPointSize = 64;
  }

  /* ------------------------------------------------------------------ *
   * Theme
   * ------------------------------------------------------------------ */
  var currentTheme = docEl.classList.contains('light') ? 'light' : 'dark';
  var coreValue = 1;
  var lineAlphaValue = 0.34;

  function paintColors() {
    var pal = PALETTE[currentTheme] || PALETTE.dark;
    var light = currentTheme === 'light';
    var mul = light ? [0.9, 0.94, 0.8] : [1, 1, 1];
    for (var i = 0; i < TOTAL; i++) {
      var i4 = i * 4;
      if (i === FLARE) {
        colBuf[i4] = light ? 0.16 : 0.84;
        colBuf[i4 + 1] = light ? 0.62 : 0.98;
        colBuf[i4 + 2] = light ? 0.5 : 0.86;
        colBuf[i4 + 3] = 0;
        continue;
      }
      var c = pal[tint[i]];
      colBuf[i4] = c[0];
      colBuf[i4 + 1] = c[1];
      colBuf[i4 + 2] = c[2];
      colBuf[i4 + 3] = baseAlpha[i] * mul[kind[i]];
    }
    lastFlareA = -1;
    colorDirty = true;
  }

  function applyTheme() {
    currentTheme = docEl.classList.contains('light') ? 'light' : 'dark';
    var light = currentTheme === 'light';
    coreValue = light ? 0 : 0.85;
    lineAlphaValue = light ? 0.25 : 0.34;
    if (gl) {
      gl.disable(gl.BLEND);
      gl.enable(gl.BLEND);
      if (light) {
        gl.blendFunc(gl.SRC_ALPHA, gl.ONE_MINUS_SRC_ALPHA);
      } else {
        gl.blendFunc(gl.SRC_ALPHA, gl.ONE);
      }
    }
    paintColors();
    if (!running) {
      render();
    }
  }

  if ('MutationObserver' in window) {
    var themeObserver = new MutationObserver(function () {
      if ((docEl.classList.contains('light') ? 'light' : 'dark') !== currentTheme) {
        applyTheme();
      }
    });
    themeObserver.observe(docEl, { attributes: true, attributeFilter: ['class'] });
  }

  /* ------------------------------------------------------------------ *
   * Camera & math
   * ------------------------------------------------------------------ */
  var FOV = 47 * Math.PI / 180;
  var TAN_HALF = Math.tan(FOV / 2);
  var CAM_BASE = coarse ? 24.5 : 22.8;
  var proj = new Float32Array(16);
  var view = new Float32Array(16);
  var viewProj = new Float32Array(16);
  var eye = new Float32Array(3);
  var fwd = new Float32Array(3);
  var right = new Float32Array(3);
  var upv = new Float32Array(3);
  var worldW = 0;
  var worldH = 0;
  var aspect = 1;
  var dpr = 1;

  function perspective(out, fovy, asp, near, far) {
    var f = 1 / Math.tan(fovy / 2);
    var nf = 1 / (near - far);
    out[0] = f / asp; out[1] = 0; out[2] = 0; out[3] = 0;
    out[4] = 0; out[5] = f; out[6] = 0; out[7] = 0;
    out[8] = 0; out[9] = 0; out[10] = (far + near) * nf; out[11] = -1;
    out[12] = 0; out[13] = 0; out[14] = 2 * far * near * nf; out[15] = 0;
  }

  function lookAt(out, e, target, up) {
    var zx = e[0] - target[0];
    var zy = e[1] - target[1];
    var zz = e[2] - target[2];
    var zl = 1 / Math.sqrt(zx * zx + zy * zy + zz * zz);
    zx *= zl; zy *= zl; zz *= zl;
    var xx = up[1] * zz - up[2] * zy;
    var xy = up[2] * zx - up[0] * zz;
    var xz = up[0] * zy - up[1] * zx;
    var xl = 1 / Math.sqrt(xx * xx + xy * xy + xz * xz);
    xx *= xl; xy *= xl; xz *= xl;
    var yx = zy * xz - zz * xy;
    var yy = zz * xx - zx * xz;
    var yz = zx * xy - zy * xx;
    out[0] = xx; out[1] = yx; out[2] = zx; out[3] = 0;
    out[4] = xy; out[5] = yy; out[6] = zy; out[7] = 0;
    out[8] = xz; out[9] = yz; out[10] = zz; out[11] = 0;
    out[12] = -(xx * e[0] + xy * e[1] + xz * e[2]);
    out[13] = -(yx * e[0] + yy * e[1] + yz * e[2]);
    out[14] = -(zx * e[0] + zy * e[1] + zz * e[2]);
    out[15] = 1;
  }

  function mul4(out, a, b) {
    var i, j;
    for (j = 0; j < 4; j++) {
      var b0 = b[j * 4], b1 = b[j * 4 + 1], b2 = b[j * 4 + 2], b3 = b[j * 4 + 3];
      for (i = 0; i < 4; i++) {
        out[j * 4 + i] = a[i] * b0 + a[4 + i] * b1 + a[8 + i] * b2 + a[12 + i] * b3;
      }
    }
  }

  /* ------------------------------------------------------------------ *
   * State
   * ------------------------------------------------------------------ */
  var time = 0;
  var fade = 0;
  var streamRot = 0;
  var scrollT = 0;
  var scrollS = 0;
  var scrollMax = 1;

  var pointerT = { x: 0, y: 0 };
  var pointerS = { x: 0, y: 0 };
  var pointerActive = false;
  var pointerIdle = 0;

  var pointerW = [0, 0, 0];
  var flarePos = [0, 0, 0];
  var flareA = 0;
  var flareBoost = 0;
  var lastFlareA = -1;
  var colorDirty = true;
  var pulses = [];
  var cam = { dist: CAM_BASE, theta: 0, phi: 0.52 };

  function measure() {
    worldW = window.innerWidth || docEl.clientWidth || 1;
    worldH = window.innerHeight || docEl.clientHeight || 1;
    aspect = worldW / worldH;
    dpr = Math.min(window.devicePixelRatio || 1, DPR_CAP);
    var cw = Math.max(1, Math.round(worldW * dpr));
    var ch = Math.max(1, Math.round(worldH * dpr));
    if (canvas.width !== cw || canvas.height !== ch) {
      canvas.width = cw;
      canvas.height = ch;
    }
    var doc = document.documentElement;
    scrollMax = Math.max(1, (doc.scrollHeight || 1) - worldH);
    scrollT = Math.min(1, Math.max(0, (window.scrollY || window.pageYOffset || 0) / scrollMax));
  }

  function updateCamera(dt) {
    var ease = dt > 0 ? 1 - Math.exp(-dt * 4.5) : 1;
    pointerS.x += (pointerT.x - pointerS.x) * ease;
    pointerS.y += (pointerT.y - pointerS.y) * ease;
    scrollS += (scrollT - scrollS) * (dt > 0 ? 1 - Math.exp(-dt * 3.2) : 1);

    var zoom = 1 / Math.max(0.35, Math.min(1, aspect));
    var zoomFactor = 1 + (zoom - 1) * 0.52;
    var dist = CAM_BASE * zoomFactor - scrollS * 3.2 + Math.sin(time * 0.1) * 0.42;
    var theta = time * 0.048 + pointerS.x * 0.1 + scrollS * 0.72;
    var phi = 0.52 + Math.sin(time * 0.065) * 0.07 + pointerS.y * 0.06 + scrollS * 0.14;
    phi = Math.max(0.27, Math.min(1.03, phi));
    var cp = Math.cos(phi);
    cam.dist = dist;
    cam.theta = theta;
    cam.phi = phi;
    eye[0] = Math.sin(theta) * cp * dist;
    eye[1] = Math.sin(phi) * dist;
    eye[2] = Math.cos(theta) * cp * dist;

    perspective(proj, FOV, aspect, 0.1, 120);
    lookAt(view, eye, [0, 0, 0], [0, 1, 0]);
    mul4(viewProj, proj, view);

    fwd[0] = -eye[0] / dist;
    fwd[1] = -eye[1] / dist;
    fwd[2] = -eye[2] / dist;
    var rx = -fwd[2], rz = fwd[0];
    var rl = Math.sqrt(rx * rx + rz * rz) || 1;
    right[0] = rx / rl; right[1] = 0; right[2] = rz / rl;
    upv[0] = right[1] * fwd[2] - right[2] * fwd[1];
    upv[1] = right[2] * fwd[0] - right[0] * fwd[2];
    upv[2] = right[0] * fwd[1] - right[1] * fwd[0];
  }

  function updatePointerWorld() {
    var sx = pointerS.x * TAN_HALF * aspect;
    var sy = pointerS.y * TAN_HALF;
    var dx = fwd[0] + right[0] * sx + upv[0] * sy;
    var dy = fwd[1] + right[1] * sx + upv[1] * sy;
    var dz = fwd[2] + right[2] * sx + upv[2] * sy;
    var dl = Math.sqrt(dx * dx + dy * dy + dz * dz) || 1;
    dx /= dl; dy /= dl; dz /= dl;
    var denom = dx * fwd[0] + dy * fwd[1] + dz * fwd[2];
    var tHit = cam.dist / (Math.abs(denom) < 0.08 ? 0.08 : denom);
    pointerW[0] = eye[0] + dx * tHit;
    pointerW[1] = eye[1] + dy * tHit;
    pointerW[2] = eye[2] + dz * tHit;
  }

  var tmpPoint = [0, 0, 0];
  var tmpRot = [0, 0, 0];

  function step(dt) {
    time += dt;
    var i, i3, p, f;
    streamRot += STREAM_SPEED * dt;

    updateCamera(dt);
    updatePointerWorld();

    /* packets and trails */
    for (p = 0; p < packets.length; p++) {
      var pk = packets[p];
      pk.progress += pk.speed * dt * 0.12;
      if (pk.progress > 1) {
        pk.progress -= 1;
      } else if (pk.progress < 0) {
        pk.progress += 1;
      }
      var base = packetPosition(pk, pk.progress);
      tmpPoint[0] = base[0]; tmpPoint[1] = base[1]; tmpPoint[2] = base[2];
      rotatePoint(tmpPoint, streamRot, tmpRot);
      pk.trail.unshift([tmpRot[0], tmpRot[1], tmpRot[2]]);
      if (pk.trail.length > 16) {
        pk.trail.pop();
      }
    }

    for (p = pulses.length - 1; p >= 0; p--) {
      pulses[p].age += dt;
      if (pulses[p].age > 1.15) {
        pulses.splice(p, 1);
      }
    }

    var active = pointerActive ? 1 : 0;
    var px = pointerW[0], py = pointerW[1], pz = pointerW[2];
    var pr = 7.8;
    var pr2 = pr * pr;
    var t = time;
    var hasPulse = pulses.length > 0;

    for (i = 0; i < FLARE; i++) {
      i3 = i * 3;
      var hx = home[i3], hy = home[i3 + 1], hz = home[i3 + 2];
      var oRate = orbit[i];
      if (oRate !== 0) {
        var oAngle = oRate * dt;
        var oCos = Math.cos(oAngle);
        var oSin = Math.sin(oAngle);
        var rotX = hx * oCos - hz * oSin;
        var rotZ = hx * oSin + hz * oCos;
        home[i3] = rotX;
        home[i3 + 2] = rotZ;
        hx = rotX;
        hz = rotZ;
      }
      var x = pos[i3], y = pos[i3 + 1], z = pos[i3 + 2];
      var vx = vel[i3], vy = vel[i3 + 1], vz = vel[i3 + 2];

      var isBokeh = kind[i] === 2;
      var k = isBokeh ? 0.95 : 2.35;
      var c = isBokeh ? 1.25 : 1.9;
      var ax = (hx - x) * k - vx * c;
      var ay = (hy - y) * k - vy * c;
      var az = (hz - z) * k - vz * c;

      var ph = phase[i];
      ax += Math.sin(t * 0.42 + hy * 0.35 + ph) * 0.055;
      ay += Math.cos(t * 0.36 + hx * 0.31 + ph * 1.31) * 0.05;
      az += Math.sin(t * 0.31 + hx * 0.22 + ph * 0.73) * 0.045;

      if (active) {
        var dx = x - px, dy = y - py, dz = z - pz;
        var d2 = dx * dx + dy * dy + dz * dz;
        if (d2 < pr2) {
          var d = Math.sqrt(d2);
          f = 1 - d / pr;
          f = f * f;
          var w = weight[i];
          var inv = 1 / (d + 1.0);
          var nx = dx * inv, ny = dy * inv, nz = dz * inv;
          /* Signal probe: particles part around the cursor and get carried
             forward along the stream tangent instead of swirling inward. */
          var deflect = f * 44 * w;
          ax += nx * deflect * 0.55;
          ay += ny * deflect * 0.4;
          az += nz * deflect * 0.55;
          var tx = -z, tz = x;
          var tl = Math.sqrt(tx * tx + tz * tz) || 1;
          var surge = f * 64 * w;
          ax += (tx / tl) * surge;
          az += (tz / tl) * surge;
        }
      }

      if (hasPulse) {
        for (p = 0; p < pulses.length; p++) {
          var pulse = pulses[p];
          var age = pulse.age;
          var power = 124 * Math.max(0, 1 - age / 1.08);
          if (power <= 0.01) {
            continue;
          }
          var qx = x - pulse.x, qy = y - pulse.y, qz = z - pulse.z;
          var qd = Math.sqrt(qx * qx + qy * qy + qz * qz) + 0.0001;
          var rad = 0.7 + age * 19;
          var width = 2.2 + age * 3.4;
          var diff = Math.abs(qd - rad);
          if (diff < width) {
            f = 1 - diff / width;
            f = f * f;
            var pf = f * power * weight[i] / qd;
            ax += qx * pf;
            ay += qy * pf;
            az += qz * pf * 0.7;
          }
        }
      }

      vx += ax * dt;
      vy += ay * dt;
      vz += az * dt;

      var sp2 = vx * vx + vy * vy + vz * vz;
      if (sp2 > 900) {
        var sp = 30 / Math.sqrt(sp2);
        vx *= sp; vy *= sp; vz *= sp;
      }
      x += vx * dt;
      y += vy * dt;
      z += vz * dt;

      if (!isFinite(x) || !isFinite(y) || !isFinite(z) || Math.abs(x) > 90 || Math.abs(y) > 90 || Math.abs(z) > 90) {
        x = hx; y = hy; z = hz;
        vx = 0; vy = 0; vz = 0;
      }

      vel[i3] = vx; vel[i3 + 1] = vy; vel[i3 + 2] = vz;
      pos[i3] = x; pos[i3 + 1] = y; pos[i3 + 2] = z;
    }

    var fe = 1 - Math.exp(-dt * 9);
    flarePos[0] += (px - flarePos[0]) * fe;
    flarePos[1] += (py - flarePos[1]) * fe;
    flarePos[2] += (pz - flarePos[2]) * fe;
    var fi3 = FLARE * 3;
    pos[fi3] = flarePos[0];
    pos[fi3 + 1] = flarePos[1];
    pos[fi3 + 2] = flarePos[2];

    flareBoost *= Math.exp(-dt * 3.4);
    var flareTarget = pointerActive ? 0.18 + flareBoost * 0.75 : 0;
    flareA += (flareTarget - flareA) * (1 - Math.exp(-dt * 6));
    if (Math.abs(flareA - lastFlareA) > 0.004) {
      colBuf[FLARE * 4 + 3] = flareA;
      lastFlareA = flareA;
      colorDirty = true;
    }
  }

  /* ------------------------------------------------------------------ *
   * Render
   * ------------------------------------------------------------------ */
  function bindAttrib(loc, buf, size, stride, offset) {
    if (loc < 0) {
      return;
    }
    gl.bindBuffer(gl.ARRAY_BUFFER, buf);
    gl.enableVertexAttribArray(loc);
    gl.vertexAttribPointer(loc, size, gl.FLOAT, false, stride, offset);
  }

  var scaleValue = 1;

  function pushFxVertex(x, y, z, color, alpha) {
    if (fxVertexCount >= MAX_FX_VERTS) {
      return;
    }
    var offset = fxVertexCount * 7;
    fxData[offset] = x;
    fxData[offset + 1] = y;
    fxData[offset + 2] = z;
    fxData[offset + 3] = color[0];
    fxData[offset + 4] = color[1];
    fxData[offset + 5] = color[2];
    fxData[offset + 6] = alpha;
    fxVertexCount++;
  }

  function pushFxLine(x1, y1, z1, x2, y2, z2, color, a1, a2) {
    if (fxVertexCount + 2 > MAX_FX_VERTS) {
      return;
    }
    pushFxVertex(x1, y1, z1, color, a1);
    pushFxVertex(x2, y2, z2, color, a2);
  }

  function buildFx() {
    fxVertexCount = 0;
    var colors = FX_COLORS[currentTheme] || FX_COLORS.dark;
    var alphaScale = fade;
    if (alphaScale <= 0.002) {
      return;
    }

    /* Data packet trails */
    for (var k = 0; k < packets.length; k++) {
      var pk = packets[k];
      var trail = pk.trail;
      var ptint = pk.tint;
      var packetColor = ptint === 6 ? colors.white : ptint === 2 ? colors.teal : ptint === 3 ? colors.cyan : ptint === 5 ? colors.mint : colors.emerald;
      /* Data packets flare brighter when they stream past the probe. */
      var pBoost = 1;
      if (pointerActive && trail.length) {
        var bhx = trail[0][0] - pointerW[0], bhy = trail[0][1] - pointerW[1], bhz = trail[0][2] - pointerW[2];
        pBoost = 1 + 1.5 * Math.exp(-(bhx * bhx + bhy * bhy + bhz * bhz) * 0.05);
      }
      for (var j = 1; j < trail.length; j++) {
        var tailFade = Math.pow(1 - j / trail.length, 1.35);
        var headFade = Math.pow(1 - (j - 1) / trail.length, 1.35);
        pushFxLine(
          trail[j - 1][0], trail[j - 1][1], trail[j - 1][2],
          trail[j][0], trail[j][1], trail[j][2],
          packetColor,
          headFade * 1.3 * alphaScale * pBoost,
          tailFade * 1.1 * alphaScale * pBoost
        );
      }
      if (trail.length > 1) {
        pushFxLine(
          trail[0][0], trail[0][1], trail[0][2],
          trail[1][0], trail[1][1], trail[1][2],
          colors.white,
          1.35 * alphaScale * pBoost,
          0.5 * alphaScale * pBoost
        );
      }
    }

    /* Signal probe: hex lock frame, six vertex nodes, inner counter triangle. */
    if (pointerActive) {
      var px = pointerW[0], py = pointerW[1], pz = pointerW[2];
      var probeR = 0.94 + Math.sin(time * 2.8) * 0.045;
      var hexRot = time * 0.55;
      var probeA = (0.86 + 0.14 * Math.sin(time * 4.6)) * alphaScale;
      for (var edge = 0; edge < 6; edge++) {
        var ea0 = hexRot + edge * 1.047197551;
        var ea1 = ea0 + 1.047197551;
        var x0 = Math.cos(ea0) * probeR, y0 = Math.sin(ea0) * probeR;
        var x1 = Math.cos(ea1) * probeR, y1 = Math.sin(ea1) * probeR;
        var sx = x0 + (x1 - x0) * 0.13, sy = y0 + (y1 - y0) * 0.13;
        var emx = x0 + (x1 - x0) * 0.5, emy = y0 + (y1 - y0) * 0.5;
        var ex = x0 + (x1 - x0) * 0.87, ey = y0 + (y1 - y0) * 0.87;
        var edgeCol = edge % 2 === 0 ? colors.emerald : colors.teal;
        pushFxLine(
          px + right[0] * sx + upv[0] * sy,
          py + right[1] * sx + upv[1] * sy,
          pz + right[2] * sx + upv[2] * sy,
          px + right[0] * emx + upv[0] * emy,
          py + right[1] * emx + upv[1] * emy,
          pz + right[2] * emx + upv[2] * emy,
          edgeCol, 0.5 * probeA, 1.15 * probeA
        );
        pushFxLine(
          px + right[0] * emx + upv[0] * emy,
          py + right[1] * emx + upv[1] * emy,
          pz + right[2] * emx + upv[2] * emy,
          px + right[0] * ex + upv[0] * ey,
          py + right[1] * ex + upv[1] * ey,
          pz + right[2] * ex + upv[2] * ey,
          edgeCol, 1.15 * probeA, 0.5 * probeA
        );

        /* Vertex node at the start of the edge: outward tick plus bracket. */
        var nodeA = (0.72 + 0.28 * Math.sin(time * 3.4 + edge * 0.9)) * probeA;
        var nx2 = Math.cos(ea0), ny2 = Math.sin(ea0);
        var tgx = -ny2, tgy = nx2;
        var rInner = probeR * 1.08;
        var rOuter = probeR * 1.24;
        pushFxLine(
          px + right[0] * nx2 * rInner + upv[0] * ny2 * rInner,
          py + right[1] * nx2 * rInner + upv[1] * ny2 * rInner,
          pz + right[2] * nx2 * rInner + upv[2] * ny2 * rInner,
          px + right[0] * nx2 * rOuter + upv[0] * ny2 * rOuter,
          py + right[1] * nx2 * rOuter + upv[1] * ny2 * rOuter,
          pz + right[2] * nx2 * rOuter + upv[2] * ny2 * rOuter,
          colors.white, nodeA, 0.08 * probeA
        );
        var tickHalf = probeR * 0.13;
        pushFxLine(
          px + right[0] * (x0 - tgx * tickHalf) + upv[0] * (y0 - tgy * tickHalf),
          py + right[1] * (x0 - tgx * tickHalf) + upv[1] * (y0 - tgy * tickHalf),
          pz + right[2] * (x0 - tgx * tickHalf) + upv[2] * (y0 - tgy * tickHalf),
          px + right[0] * (x0 + tgx * tickHalf) + upv[0] * (y0 + tgy * tickHalf),
          py + right[1] * (x0 + tgx * tickHalf) + upv[1] * (y0 + tgy * tickHalf),
          pz + right[2] * (x0 + tgx * tickHalf) + upv[2] * (y0 + tgy * tickHalf),
          colors.mint, nodeA * 0.85, nodeA * 0.85
        );
      }

      /* Inner lock triangle counter-rotates against the hex frame. */
      var triR = probeR * 0.34;
      var triRot = -hexRot * 1.7;
      var ptx = 0, pty = 0;
      for (var tk = 0; tk <= 3; tk++) {
        var ta = triRot + tk * 2.094395102;
        var tpx = Math.cos(ta) * triR, tpy = Math.sin(ta) * triR;
        if (tk > 0) {
          pushFxLine(
            px + right[0] * ptx + upv[0] * pty,
            py + right[1] * ptx + upv[1] * pty,
            pz + right[2] * ptx + upv[2] * pty,
            px + right[0] * tpx + upv[0] * tpy,
            py + right[1] * tpx + upv[1] * tpy,
            pz + right[2] * tpx + upv[2] * tpy,
            colors.mint, 0.55 * alphaScale, 0.55 * alphaScale
          );
        }
        ptx = tpx;
        pty = tpy;
      }
    }

    /* Hex pulse from taps: two counter-rotating hex waves with vertex ticks. */
    for (var p = 0; p < pulses.length; p++) {
      var pulse = pulses[p];
      var progress = pulse.age / 1.15;
      if (progress >= 1) {
        continue;
      }
      var fadeP = Math.pow(1 - progress, 1.35) * alphaScale;
      var radius = 0.55 + pulse.age * 18.5;
      var spin = pulse.spin || 1;
      for (var wave = 0; wave < 2; wave++) {
        var wr = radius * (wave === 0 ? 1 : 0.66);
        var wRot = pulse.rot + spin * time * (wave === 0 ? 0.9 : -1.4);
        var waveCol = wave === 0 ? (p % 2 === 0 ? colors.emerald : colors.cyan) : colors.white;
        var wf = fadeP * (wave === 0 ? 1.35 : 0.75);
        for (var he = 0; he < 6; he++) {
          var ha0 = wRot + he * 1.047197551;
          var ha1 = ha0 + 1.047197551;
          var wx0 = Math.cos(ha0) * wr, wy0 = Math.sin(ha0) * wr;
          var wx1 = Math.cos(ha1) * wr, wy1 = Math.sin(ha1) * wr;
          pushFxLine(
            pulse.x + right[0] * wx0 + upv[0] * wy0,
            pulse.y + right[1] * wx0 + upv[1] * wy0,
            pulse.z + right[2] * wx0 + upv[2] * wy0,
            pulse.x + right[0] * wx1 + upv[0] * wy1,
            pulse.y + right[1] * wx1 + upv[1] * wy1,
            pulse.z + right[2] * wx1 + upv[2] * wy1,
            waveCol, wf, wf
          );
          if (wave === 0) {
            var vr = wr * 1.16;
            pushFxLine(
              pulse.x + right[0] * wx0 + upv[0] * wy0,
              pulse.y + right[1] * wx0 + upv[1] * wy0,
              pulse.z + right[2] * wx0 + upv[2] * wy0,
              pulse.x + right[0] * Math.cos(ha0) * vr + upv[0] * Math.sin(ha0) * vr,
              pulse.y + right[1] * Math.cos(ha0) * vr + upv[1] * Math.sin(ha0) * vr,
              pulse.z + right[2] * Math.cos(ha0) * vr + upv[2] * Math.sin(ha0) * vr,
              colors.mint, wf * 0.95, 0.05
            );
          }
        }
      }
    }
  }

  function render() {
    gl.viewport(0, 0, canvas.width, canvas.height);
    gl.clearColor(0, 0, 0, 0);
    gl.clear(gl.COLOR_BUFFER_BIT);

    gl.bindBuffer(gl.ARRAY_BUFFER, posBuf);
    gl.bufferSubData(gl.ARRAY_BUFFER, 0, pos);
    if (colorDirty) {
      gl.bindBuffer(gl.ARRAY_BUFFER, colBufGL);
      gl.bufferSubData(gl.ARRAY_BUFFER, 0, colBuf);
      colorDirty = false;
    }

    var ptrX = pointerActive ? pointerW[0] : 9999;
    var ptrY = pointerActive ? pointerW[1] : 9999;
    var ptrZ = pointerActive ? pointerW[2] : 9999;

    if (edgeCount > 0) {
      gl.useProgram(lineProg.program);
      bindAttrib(lineProg.a.aPos, posBuf, 3, 12, 0);
      bindAttrib(lineProg.a.aColor, colBufGL, 3, 16, 0);
      gl.uniformMatrix4fv(lineProg.u.uViewProj, false, viewProj);
      gl.uniform3fv(lineProg.u.uCam, eye);
      gl.uniform3f(lineProg.u.uPointer, ptrX, ptrY, ptrZ);
      gl.uniform1f(lineProg.u.uLineAlpha, lineAlphaValue);
      gl.uniform1f(lineProg.u.uFade, fade);
      gl.uniform1f(lineProg.u.uFogNear, 9);
      gl.uniform1f(lineProg.u.uFogFar, 72);
      gl.bindBuffer(gl.ELEMENT_ARRAY_BUFFER, edgeBuf);
      gl.drawElements(gl.LINES, edgeCount * 2, gl.UNSIGNED_SHORT, 0);
      gl.bindBuffer(gl.ELEMENT_ARRAY_BUFFER, null);
      gl.disableVertexAttribArray(lineProg.a.aPos);
      gl.disableVertexAttribArray(lineProg.a.aColor);
    }

    buildFx();
    if (fxVertexCount > 0) {
      gl.bindBuffer(gl.ARRAY_BUFFER, fxBuf);
      gl.bufferSubData(gl.ARRAY_BUFFER, 0, fxData.subarray(0, fxVertexCount * 7));
      gl.useProgram(fxProg.program);
      bindAttrib(fxProg.a.aPos, fxBuf, 3, 28, 0);
      bindAttrib(fxProg.a.aColor, fxBuf, 4, 28, 12);
      gl.uniformMatrix4fv(fxProg.u.uViewProj, false, viewProj);
      gl.drawArrays(gl.LINES, 0, fxVertexCount);
      gl.disableVertexAttribArray(fxProg.a.aPos);
      gl.disableVertexAttribArray(fxProg.a.aColor);
    }

    scaleValue = canvas.height * 0.5 * (1 / Math.tan(FOV / 2));
    gl.useProgram(pointProg.program);
    bindAttrib(pointProg.a.aPos, posBuf, 3, 12, 0);
    bindAttrib(pointProg.a.aColor, colBufGL, 4, 16, 0);
    bindAttrib(pointProg.a.aProp, propBufGL, 2, 8, 0);
    gl.uniformMatrix4fv(pointProg.u.uViewProj, false, viewProj);
    gl.uniform3fv(pointProg.u.uCam, eye);
    gl.uniform1f(pointProg.u.uTime, time);
    gl.uniform1f(pointProg.u.uScale, scaleValue);
    gl.uniform1f(pointProg.u.uMaxSize, Math.min(maxPointSize, 240 * dpr));
    gl.uniform1f(pointProg.u.uFade, fade);
    gl.uniform1f(pointProg.u.uFogNear, 10);
    gl.uniform1f(pointProg.u.uFogFar, 72);
    gl.uniform1f(pointProg.u.uCore, coreValue);

    gl.drawArrays(gl.POINTS, 0, FAR + DUST);
    gl.drawArrays(gl.POINTS, FAR + DUST, BOKEH);
    gl.drawArrays(gl.POINTS, FLARE, 1);

    gl.disableVertexAttribArray(pointProg.a.aPos);
    gl.disableVertexAttribArray(pointProg.a.aColor);
    gl.disableVertexAttribArray(pointProg.a.aProp);
  }

  /* ------------------------------------------------------------------ *
   * Loop control
   * ------------------------------------------------------------------ */
  var rafId = 0;
  var running = false;
  var lastNow = 0;
  var fadeStart = 0;

  function frame(now) {
    rafId = 0;
    if (!running) {
      return;
    }
    if (!fadeStart) {
      fadeStart = now;
    }
    var dt = lastNow ? (now - lastNow) / 1000 : 0.016;
    if (dt > 0.05) {
      dt = 0.033;
    }
    if (dt < 0.001) {
      dt = 0.001;
    }
    lastNow = now;

    if (fade < 1) {
      fade = Math.min(1, (now - fadeStart) / 1100);
    }

    if (pointerActive) {
      pointerIdle += dt;
      if (pointerIdle > 2.2) {
        pointerActive = false;
      }
    }

    step(dt);
    render();

    if (running) {
      rafId = window.requestAnimationFrame(frame);
    }
  }

  function start() {
    if (running || reduceMotion.matches || document.hidden) {
      return;
    }
    running = true;
    lastNow = 0;
    if (!rafId) {
      rafId = window.requestAnimationFrame(frame);
    }
  }

  function stop() {
    running = false;
    if (rafId) {
      window.cancelAnimationFrame(rafId);
      rafId = 0;
    }
  }

  /* ------------------------------------------------------------------ *
   * Events
   * ------------------------------------------------------------------ */
  function setPointerFromEvent(event) {
    pointerT.x = (event.clientX / worldW) * 2 - 1;
    pointerT.y = 1 - (event.clientY / worldH) * 2;
    if (!pointerActive) {
      pointerS.x = pointerT.x;
      pointerS.y = pointerT.y;
    }
    pointerActive = true;
    pointerIdle = 0;
  }

  window.addEventListener('pointermove', function (event) {
    if (event.pointerType === 'touch' && !event.isPrimary) {
      return;
    }
    setPointerFromEvent(event);
  }, { passive: true });

  window.addEventListener('pointerdown', function (event) {
    if (reduceMotion.matches || (event.pointerType === 'mouse' && event.button !== 0)) {
      return;
    }
    setPointerFromEvent(event);
    var target = event.target;
    if (target && target.closest && target.closest('a, button, input, textarea, select, label, [role="button"], .modal, .promo-modal')) {
      flareBoost = Math.min(1.2, flareBoost + 0.25);
      return;
    }
    pointerActive = true;
    pointerIdle = 0;
    updateCamera(0);
    updatePointerWorld();
    pulses.push({
      x: pointerW[0], y: pointerW[1], z: pointerW[2],
      age: 0,
      rot: time + pulses.length * 0.8,
      spin: pulses.length % 2 === 0 ? 1 : -1
    });
    if (pulses.length > MAX_PULSES) {
      pulses.shift();
    }
    flareBoost = 1.1;
    if (!running) {
      render();
    }
  }, { passive: true });

  window.addEventListener('pointerleave', function () {
    pointerActive = false;
  });

  document.addEventListener('visibilitychange', function () {
    if (document.hidden) {
      stop();
    } else if (!reduceMotion.matches) {
      start();
    }
  });

  var resizeRaf = 0;
  function onResize() {
    if (resizeRaf) {
      return;
    }
    resizeRaf = window.requestAnimationFrame(function () {
      resizeRaf = 0;
      measure();
      if (!running) {
        updateCamera(0);
        render();
      }
    });
  }
  window.addEventListener('resize', onResize, { passive: true });
  window.addEventListener('orientationchange', onResize, { passive: true });
  window.addEventListener('load', function () {
    measure();
  });

  function onMotionPreference() {
    if (reduceMotion.matches) {
      stop();
      fade = 1;
      pointerActive = false;
      pulses.length = 0;
      flareA = 0;
      colBuf[FLARE * 4 + 3] = 0;
      colorDirty = true;
      time = 0;
      updateCamera(0);
      render();
    } else {
      fade = 1;
      start();
    }
  }
  if (reduceMotion.addEventListener) {
    reduceMotion.addEventListener('change', onMotionPreference);
  } else if (reduceMotion.addListener) {
    reduceMotion.addListener(onMotionPreference);
  }

  canvas.addEventListener('webglcontextlost', function (event) {
    event.preventDefault();
    stop();
  }, false);

  /* ------------------------------------------------------------------ *
   * Boot
   * ------------------------------------------------------------------ */
  measure();
  applyTheme();
  if (reduceMotion.matches) {
    fade = 1;
    updateCamera(0);
    render();
  } else {
    fade = 0;
    start();
  }
})();

/* Ambient UI layer: pointer aura and reading progress, independent of WebGL. */
(function () {
  var aura = document.getElementById('elabAura');
  var bar = document.getElementById('elabProgress');
  var fine = window.matchMedia('(hover: hover) and (pointer: fine)').matches;
  var reduce = window.matchMedia('(prefers-reduced-motion: reduce)').matches;

  if (aura && fine && !reduce) {
    var auraFrame = 0;
    var mx = 0;
    var my = 0;
    window.addEventListener('pointermove', function (event) {
      mx = event.clientX;
      my = event.clientY;
      if (!auraFrame) {
        auraFrame = window.requestAnimationFrame(function () {
          auraFrame = 0;
          aura.style.setProperty('--ela-x', mx + 'px');
          aura.style.setProperty('--ela-y', my + 'px');
          aura.classList.add('on');
        });
      }
    }, { passive: true });
    document.addEventListener('pointerleave', function () {
      aura.classList.remove('on');
    });
  }

  if (bar) {
    var ticking = false;
    var update = function () {
      ticking = false;
      var doc = document.documentElement;
      var max = doc.scrollHeight - window.innerHeight;
      var progress = max > 0 ? Math.min(1, Math.max(0, (window.scrollY || window.pageYOffset || 0) / max)) : 0;
      bar.style.transform = 'scaleX(' + progress.toFixed(4) + ')';
    };
    var request = function () {
      if (!ticking) {
        ticking = true;
        window.requestAnimationFrame(update);
      }
    };
    window.addEventListener('scroll', request, { passive: true });
    window.addEventListener('resize', request);
    window.addEventListener('hashchange', function () {
      window.setTimeout(request, 60);
    });
    update();
  }
})();
