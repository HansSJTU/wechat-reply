// A point cloud in four poses. Coordinates in the model are measured in a
// 520-unit square. The CSS anchor positions that square on any size of screen.
(() => {
  const canvas = document.getElementById("dust");
  const sky = document.getElementById("stars");
  const anchor = document.getElementById("anchor");
  const story = document.querySelector(".story");
  const [first, second] = story.querySelectorAll(".scene");
  const compact = matchMedia("(max-width: 780px), (max-aspect-ratio: 9/11)");
  const TAU = 2 * Math.PI;
  const {sin, cos, sqrt, abs, pow, exp} = Math;
  const clamp = v => Math.max(0, Math.min(1, v));
  let seed = 245;
  function rand() {
    seed = 1664525 * seed + 1013904223 >>> 0;
    return seed / 4294967296;
  }
  const noise = () => (rand() + rand() + rand() - 1.5) * 2;
  const curve = (x, power) => Math.sign(x) * pow(abs(x), power);
  const mix = (a, b, f) => a.map((v, i) => v + (b[i] - v) * f);
  const ice = [.48, .84, 1], teal = [.08, 1, .84], blue = [.12, .44, 1];
  const white = [.9, 1, 1];
  const count = compact.matches ? 28500 : 48500;

  function pose() {
    const positions = new Float32Array(count * 4);
    const colors = new Float32Array(count * 4);
    let n = 0;
    return {
      positions, colors,
      add(x, y, z, color, energy, kind = 0) {
        const i = n++ * 4;
        positions.set([x, y, z, kind], i);
        colors.set([...color, energy], i);
      }
    };
  }

  function robot() {
    const head = pose();
    for (let i = 0; i < count; i++) {
      const a = TAU * rand(), b = TAU * rand(), side = rand() > .5 ? -1 : 1;
      const part = rand(), grain = .36 + .9 * rand();
      // Most grains sit on the surface. A few break away from the silhouette.
      const fuzz = .65 + 11 * pow(rand(), 12);
      let x, y, z, light, tint;
      if (part < .625) {
        // Rounded rectangular visor surround with a convex cross section.
        const u = curve(cos(a), .72), v = curve(sin(a), .72);
        const cross = Math.PI * (rand() * 1.2 - .17);
        const dx = cos(cross), dz = sin(cross);
        x = u * (179 + dx * 31);
        y = v * (121 + dx * 32);
        z = dz * 48;
        // Key light from the upper left, blue rim and reflected sea light.
        const key = Math.max(0, -.38 * u - .66 * v);
        const spec = pow(Math.max(0, key * dx + .61 * dz), 8);
        const rim = pow(abs(dx), 7);
        light = (.21 + .34 * key + .59 * spec + .39 * rim + .15 * dz) * grain;
        tint = mix(ice, blue, clamp(.46 + v * .43 + u * .2));
        tint = mix(tint, teal, clamp(-u * .63 + v * .32 + rim * .14));
        tint = mix(tint, white, clamp(.65 * spec + .38 * rim));
      } else if (part < .72) {
        // Headphones
        x = side * (211 + 33 * curve(cos(a), .84) * Math.pow(abs(cos(b)), .55));
        y = 62 * curve(sin(b), .72);
        z = -14 + 38 * sin(a) * cos(b);
        light = (.24 + .51 * abs(cos(a)) + .18 * -sin(b)) * grain;
        tint = mix([.08, .61, 1], teal, clamp(.48 + side * .33 + sin(b) * .4));
      } else if (part < .80) {
        const r = rand();
        if (r < .32) {
          x = 8 * cos(a);
          y = -145 - 60 * rand();
          z = 8 * sin(a);
          light = .53 * grain;
          tint = ice;
        } else {
          const v = 2 * rand() - 1;
          x = 21 * cos(a) * sqrt(1 - v * v);
          y = -218 + 21 * v;
          z = 21 * sin(a) * sqrt(1 - v * v);
          light = (.25 + .45 * (1 - z / 21) + .26 * -v) * grain;
          tint = mix(teal, ice, clamp(-v));
        }
      } else if (part < .84) {
        // Fold the lower right corner out into a speech bubble.
        const u = 1 - sqrt(rand()), v = rand();
        x = 62 + 86 * v + u * (105 - 86 * v);
        y = 148 - v * 35 + u * (68 + v * 35);
        z = 16 + 19 * sin(v * Math.PI) - u * 6;
        light = (.44 + .69 * pow(abs(v * 2 - 1), 3)) * grain;
        tint = mix([.08,.66,1], ice, v);
      } else if (part < .966) {
        // Rounded crescent eyes, kept separate so they can blink.
        const t = Math.PI * (.1 + rand() * .8);
        const r = 10.5 * sqrt(rand());
        x = side * 67 + 37 * cos(t) + r * cos(a);
        y = 23 - 43 * sin(t) + r * sin(a);
        z = 38 + 7 * sin(b);
        head.add(x, y + 21, z, mix(teal, white, .08 + .24 * rand()), .74 * grain, 1);
        continue;
      } else {
        // Loose sparks in the halo outside the shell.
        const r = 1 + rand() ** 2 * 1.04;
        x = 212 * curve(cos(a), .74) * r;
        y = 157 * curve(sin(a), .74) * r;
        z = noise() * 55;
        light = grain * .6 / r;
        tint = rand() > .5 ? teal : ice;
      }
      head.add(x + noise() * fuzz, y + 21 + noise() * fuzz, z + noise() * fuzz, tint, light);
    }
    return head;
  }

  function waveform() {
    const wave = pose();
    for (let i = 0; i < count; i++) {
      const x = (rand() - .5) * 515;
      const layer = rand(), phase = layer * 2.7;
      const envelope = 128 * exp(-x * x / 24500);
      const y = envelope * sin(x / 43 + phase) * cos(x / 85 - phase) + 17 * sin(x / 87 + phase);
      const scatter = 1 + 4 * layer + 18 * rand() ** 9;
      wave.add(x, y + noise() * scatter, 54 * cos(x / 62 + phase),
        mix(teal, [.25, .49, 1], clamp(.45 + x / 510 + .28 * sin(phase * 4))),
        (.2 + .57 * rand()) * (.2 + .8 * cos(x / 166)));
    }
    return wave;
  }

  function scores() {
    const bars = pose();
    const values = [.93, .24, .91, .12, .86, .72, .43];
    for (let i = 0; i < count; i++) {
      const row = Math.floor(rand() * values.length);
      const v = values[row], f = rand();
      const threshold = rand() < .048;
      if (threshold) {
        const k = Math.floor(rand() * 21);
        bars.add(114 + noise(), (k - 10) * 18 + rand() * 9, 0, white, .5);
      } else {
        const y = (row - 3) * 52;
        const r = (f > .87 ? 2 : 11) * sqrt(rand()), a = rand() * TAU;
        const u = rand() * (f > .87 ? 1 : v);
        const tint = v > .75 ? mix(teal, ice, u) : mix(blue, ice, u);
        bars.add((u - .5) * 456 + r * cos(a), y + r * sin(a) + noise(), cos(a) * 9, tint, f > .87 ? .07 : .16 + .37 * rand());
      }
    }
    return bars;
  }

  function groups() {
    const groups = pose();
    const bubbles = [[-90,-133,52],[69,-159,34],[167,-81,41],[-186,-32,30],[-149,79,47],
      [-36,154,32],[111,118,52],[194,29,28],[15,-3,96]];
    for (let i = 0; i < count; i++) {
      const center = rand() < .32;
      const [x, y, r] = center ? bubbles.at(-1) : bubbles[Math.floor(rand() * 8)];
      const a = rand() * TAU, d = .92 + noise() * .055;
      let u = curve(cos(a), .8) * d;
      let v = curve(sin(a), .8) * d * .72;
      if (rand() < .08) {
        const t = rand();
        u = .65 * t + (1 - t) * (.1 + rand() * .45);
        v = .55 + .42 * t;
      } else if (rand() < .18) {
        u = (Math.floor(rand() * 3) - 1) * .4 + .08 * cos(a);
        v = .08 * sin(a);
      }
      groups.add(x + r * u, y + r * v, (center ? 30 : -28) + noise() * 6, center ? teal : ice, (center ? .6 : .19) * (.4 + rand()));
    }
    return groups;
  }

  // Static lighting, stars and a pair of long, intersecting particle tides.
  function night(width, height, dpr) {
    const c = sky.getContext("2d");
    sky.width = width * dpr;
    sky.height = height * dpr;
    c.scale(dpr, dpr);
    seed = 693;
    const mobile = compact.matches;
    const glow = (x, y, r, rgb, alpha) => {
      const g = c.createRadialGradient(x, y, 0, x, y, r);
      g.addColorStop(0, 'rgba(' + rgb + ',' + alpha + ')');
      g.addColorStop(.28, 'rgba(' + rgb + ',' + alpha * .26 + ')');
      g.addColorStop(1, 'rgba(' + rgb + ',0)');
      c.fillStyle = g;
      c.fillRect(x - r, y - r, 2 * r, 2 * r);
    };
    c.globalCompositeOperation = "lighter";
    for (let i = 0; i < width * height / 590; i++) {
      const x = rand() * width, y = rand() * height;
      const alpha = (.12 + rand() ** 3 * .65) * (mobile ? (y > height * .43 ? .33 : .85) : (.2 + .8 * x / width));
      const r = .45 + rand() ** 5 * 1.65;
      c.fillStyle = 'rgba(150,222,255,' + alpha + ')';
      c.fillRect(x, y, r, r);
      if (r > 1.6 && alpha > .33) {
        glow(x, y, 12, "75,162,255", .44);
        c.fillStyle = "#a5eaff70";
        c.fillRect(x - 3, y + .5, 8, .65);
        c.fillRect(x + .5, y - 3, .65, 8);
      }
    }
    const heightAt = (u, v, layer) => {
      const a = sin(6.7 * u - 1.04 + v * 2.2);
      const b = sin(11.7 * u - 1.83 - v * 1.9);
      const y = layer ? .86 + .067 * sin(9 * u + 3.2 + 2 * v) + .075 * v + .028 * b :
        .838 + .073 * a + .032 * b + .1 * v - .26 * pow(u, 11);
      return height * (mobile ? .415 + (y - .85) * .36 : y);
    };
    for (let layer = 0; layer < 2; layer++) {
      const rgb = layer ? "55,94,255" : "19,192,208";
      for (let j = 0; j <= 28; j++) {
        const u = j / 28;
        glow(u * width, heightAt(u, .22, layer), width * .125, rgb, mobile ? .048 : .075);
      }
      for (let j = 0; j < 88; j++) {
        const v = pow(j / 88, 1.65);
        const row = rand();
        const d = (mobile ? 3.6 : 4.4) * (.75 + v * .86);
        for (let x = row * d; x < width; x += d) {
          const u = x / width;
          const fuzz = .42 + v * 2 + 9 * pow(rand(), 8);
          const y = heightAt(u, v, layer) + noise() * fuzz;
          const r = (.36 + rand() ** 3 * 1.3) * (1 + v * .45);
          const brightness = (.22 + .78 * row) * (.2 + .8 * rand()) * (1 - v * .7);
          const fade = mobile ? .47 : 1 - .53 * exp(-(((u - .22) * 6) ** 2));
          const color = layer ? "86,139,255" : u > .75 ? "66,196,255" : "49,239,224";
          c.fillStyle = 'rgba(' + color + ',' + brightness * fade + ')';
          c.fillRect(x + noise() * fuzz, y, r, r);
        }
      }
    }
  }

  const poses = [robot(), waveform(), scores(), groups()];
  const vertex = `
    attribute vec4 p0, p1, p2, p3, c0, c1, c2, c3;
    uniform float time, progress, scale, pixelRatio;
    uniform vec2 size, origin, cursor;
    varying vec4 color;
    varying float spark;
    mat2 rotate(float a) {
      return mat2(cos(a), sin(a), -sin(a), cos(a));
    }
    void main() {
      float s = floor(progress);
      vec4 A = s < .5 ? p0 : s < 1.5 ? p1 : p2;
      vec4 B = s < .5 ? p1 : s < 1.5 ? p2 : p3;
      vec4 ca = s < .5 ? c0 : s < 1.5 ? c1 : c2;
      vec4 cb = s < .5 ? c1 : s < 1.5 ? c2 : c3;
      float q = fract(p0.y * 31.012 + p0.z * .298);
      float r = fract(p0.x * 21.51 - p0.y);
      float f = smoothstep(.18 + .24*q, .58 + .24*q, progress - s);
      vec3 p = mix(A.xyz, B.xyz, f);
      float cloud = sin(f * 3.14159);
      float face = 1. - smoothstep(.2, .72, progress);
      float sound = 1. - smoothstep(.18, .7, abs(progress - 1.));
      float chats = smoothstep(2.25, 2.85, progress);
      float angle = 67. * q;
      p.xyz += cloud * (30. + 125. * r) * vec3(sin(angle), cos(angle), cos(angle*1.8));
      p.xy += (.38 + 1.2 * r) * vec2(sin(time*.76 + angle), cos(time*.62 + 2.3*angle));
      p.y += sound * (sin(time * 2. + p.x * .023) * 17. + p.y * sin(time * 1.9 + p.x * .014) * .21);
      p.y += chats * sin(time * 1.3 + p.x * .012) * 8.;
      float blink = smoothstep(.993, 1., cos(time * 1.22 + 2.));
      p.y = mix(p.y, 26., blink * .91 * p0.w * face);
      float yaw = face * (-.21 + .064 * sin(time * .56)) + cursor.x * .16;
      float pitch = -.08 * face + cursor.y * .12;
      p.xz = rotate(-yaw) * p.xz;
      p.yz = rotate(-pitch) * p.yz;
      p.xy = rotate(face * (-.107 + .018 * sin(time * .86))) * p.xy;
      p.y += 6. * sin(time * 1.33);
      float perspective = 1. + (p.z / 1080.);
      vec2 v = origin + p.xy * scale * perspective;
      gl_Position = vec4(v / size * vec2(2.,-2.) + vec2(-1.,1.), 0., 1.);
      spark = smoothstep(.984, 1., r) * (.6 + .4 * sin(time * 2.4 + angle));
      gl_PointSize = (5. + 5.2 * r + 10. * spark) * pixelRatio * max(scale, .58) * perspective;
      color = mix(ca, cb, f);
      color.a *= (.79 + .32 * sin(time * 1.46 + angle) + .22 * r + spark) * (1. - cloud * .44);
    }`;
  const fragment = `
    precision mediump float;
    varying vec4 color;
    varying float spark;
    void main() {
      vec2 uv = gl_PointCoord - .5;
      float dist = dot(uv,uv);
      float core = exp(-dist * 95.);
      float halo = exp(-dist * 18.);
      float a = (core + halo * (.095 + .08 * spark)) * color.a;
      gl_FragColor = vec4(color.rgb * a, a * .72);
    }`;

  function renderer(gl) {
    const program = gl.createProgram();
    for (const [kind, source] of [[gl.VERTEX_SHADER, vertex], [gl.FRAGMENT_SHADER, fragment]]) {
      const shader = gl.createShader(kind);
      gl.shaderSource(shader, source);
      gl.compileShader(shader);
      if (!gl.getShaderParameter(shader, gl.COMPILE_STATUS)) throw Error(gl.getShaderInfoLog(shader));
      gl.attachShader(program, shader);
      gl.deleteShader(shader);
    }
    gl.linkProgram(program);
    if (!gl.getProgramParameter(program, gl.LINK_STATUS)) throw Error(gl.getProgramInfoLog(program));
    gl.useProgram(program);
    function buffer(name, data) {
      const location = gl.getAttribLocation(program, name);
      gl.bindBuffer(gl.ARRAY_BUFFER, gl.createBuffer());
      gl.bufferData(gl.ARRAY_BUFFER, data, gl.STATIC_DRAW);
      gl.enableVertexAttribArray(location);
      gl.vertexAttribPointer(location, 4, gl.FLOAT, false, 0, 0);
    }
    poses.forEach(({positions, colors}, i) => {
      buffer("p" + i, positions);
      buffer("c" + i, colors);
    });
    gl.enable(gl.BLEND);
    gl.blendFuncSeparate(gl.ONE, gl.ONE, gl.ONE, gl.ONE_MINUS_SRC_ALPHA);
    const u = name => gl.getUniformLocation(program, name);
    const uniforms = ["size","origin","scale","pixelRatio","cursor","time","progress"].map(u);
    return (t, p, drift) => {
      gl.viewport(0, 0, canvas.width, canvas.height);
      gl.clear(gl.COLOR_BUFFER_BIT);
      gl.uniform2f(uniforms[0], width, height);
      gl.uniform2f(uniforms[1], ox, oy - drift * page * .28);
      gl.uniform1f(uniforms[2], scale);
      gl.uniform1f(uniforms[3], dpr);
      gl.uniform2f(uniforms[4], mx, my);
      gl.uniform1f(uniforms[5], t);
      gl.uniform1f(uniforms[6], Math.min(2.99999, Math.max(0, p + drift * .5)));
      gl.drawArrays(gl.POINTS, 0, count);
    };
  }

  // Software-only browsers still get a composed particle illustration per chapter.
  function staticRenderer() {
    const c = canvas.getContext("2d");
    let last = -1;
    return (_, p) => {
      const step = Math.round(p);
      if (last === step) return;
      last = step;
      const {positions: pos, colors} = poses[step];
      c.setTransform(dpr, 0, 0, dpr, 0, 0);
      c.clearRect(0, 0, width, height);
      c.translate(ox, oy);
      c.scale(scale, scale);
      if (!step) c.rotate(-.1);
      c.globalCompositeOperation = "lighter";
      for (let i = 0; i < count * 4; i += 4) {
        const rgb = [0,1,2].map(j => Math.round(colors[i + j] * 255));
        c.fillStyle = "rgba(" + rgb.join(",") + "," + clamp(colors[i+3]) + ")";
        const r = .55 + 2 * (i * .618 % 1);
        c.fillRect(pos[i] - (!step ? .2 * pos[i+2] : 0), pos[i+1], r, r);
      }
    };
  }

  const gl = canvas.getContext("webgl", {antialias: false, depth: false, alpha: true});
  let draw = gl ? renderer(gl) : staticRenderer();
  let width, height, dpr, scale, ox, oy, page;
  let time = 0, mx = 0, my = 0, targetX = 0, targetY = 0, frame = 0, lastTime = 0;
  let poseIndex = 0;
  let paused = document.documentElement.classList.contains("still");
  function render(now) {
    frame = 0;
    if (document.hidden || scrollY >= story.offsetHeight) return;
    const progress = clamp(scrollY / (3 * page)) * 3;
    const step = Math.round(progress);
    const dt = Math.min(.1, (now - lastTime) * .001);
    // Finish a morph even when the visitor stops halfway through a scroll.
    const distance = step - poseIndex;
    const speed = Math.max(1.8, abs(distance) * 4.2);
    if (paused || !lastTime || !gl) poseIndex = step;
    else poseIndex += Math.sign(distance) * Math.min(abs(distance), dt * speed);
    if (!paused) {
      time += dt;
      mx += (targetX - mx) * .065;
      my += (targetY - my) * .065;
    }
    lastTime = now;
    // Between two chapters the figure rides up with the page and loosens, then the next one settles from below.
    draw(time, poseIndex, paused || !gl ? 0 : Math.max(-.5, Math.min(.5, progress - poseIndex)));
    if (gl && !paused) request();
  }
  function request() {
    if (!frame) frame = requestAnimationFrame(render);
  }
  function resize() {
    // A mobile address bar moving does not change the small viewport.
    if (width === canvas.clientWidth && height === canvas.clientHeight &&
        dpr === Math.min(2, devicePixelRatio || 1) && scale === anchor.offsetWidth / 520) return;
    width = canvas.clientWidth;
    height = canvas.clientHeight;
    dpr = Math.min(2, devicePixelRatio || 1);
    page = second.offsetTop - first.offsetTop;
    scale = anchor.offsetWidth / 520;
    ox = anchor.offsetLeft;
    oy = anchor.offsetTop;
    canvas.width = width * dpr;
    canvas.height = height * dpr;
    night(width, height, dpr);
    if (!gl) draw = staticRenderer();
    request();
  }
  addEventListener("pointermove", e => {
    if (e.pointerType === "touch") return;
    targetX = clamp(e.clientX / width) * 2 - 1;
    targetY = clamp(e.clientY / height) * 2 - 1;
  }, {passive: true});
  addEventListener("scroll", request, {passive: true});
  addEventListener("resize", resize);
  addEventListener("motionchange", () => {
    paused = document.documentElement.classList.contains("still");
    request();
  });
  document.addEventListener("visibilitychange", request);
  canvas.addEventListener("webglcontextlost", e => { e.preventDefault(); });
  canvas.addEventListener("webglcontextrestored", () => { draw = renderer(gl); request(); });
  resize();
  anchor.firstElementChild.style.display = "none";
})();
