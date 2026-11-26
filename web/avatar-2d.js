import { clamp, createPerformance, neutralPose, smoothStep } from './avatar-motion.js';

const moods = {
  calm:      { eye: 1,    browLift: 0,   browTilt: 0,    asymmetry: 0,   form: 0,   round: 0 },
  happy:     { eye: .72, browLift: .4,  browTilt: .15,  asymmetry: 0,   form: .9,  round: 0 },
  sad:       { eye: .74, browLift: .5,  browTilt: .85,  asymmetry: 0,   form: -.8, round: 0 },
  surprised: { eye: 1.3, browLift: 1,   browTilt: .08,  asymmetry: 0,   form: 0,   round: .8 },
  angry:     { eye: .62, browLift: -.5, browTilt: -.85, asymmetry: 0,   form: -.9, round: 0 },
  puzzled:   { eye: .86, browLift: .16, browTilt: -.2,  asymmetry: .8,  form: -.25, round: .15 },
  concerned: { eye: .86, browLift: .3,  browTilt: .38,  asymmetry: 0,   form: .1,  round: 0 },
  serious:   { eye: .88, browLift: -.1, browTilt: -.25, asymmetry: 0,   form: -.1, round: 0 },
};

export async function loadLayeredAvatar(canvas, manifest, manifestURL) {
  const source = new URL(manifest.file, manifestURL);
  const moduleURL = new URL(manifest.layerModule || manifest.file, manifestURL);
  const artwork = await import(moduleURL.href);
  const asset = artwork.loadArtwork ? await artwork.loadArtwork(source, manifest, manifestURL) : artwork;
  const { layers = [] } = asset;
  const mesh = asset.rig ? (await import('./mesh-2d.js')).createMeshRenderer(asset.rig) : asset.renderer;
  const { width, height } = mesh || asset;
  const context = canvas.getContext('2d', { alpha: true });
  if (!context || (!mesh && !layers.some(([name]) => name === 'Mouth'))) throw Error('找不到二维角色图层');
  const motion = matchMedia('(prefers-reduced-motion: reduce)');
  const stage = canvas.closest('.stage');
  const moodSelect = document.querySelector('#avatar-mood');
  const motionButton = document.querySelector('#avatar-motion');
  const stateLabel = document.querySelector('#avatar-state');
  const controller = createPerformance(), demoDuration = 4400, nodDuration = 900;
  const states = { Idle: '待机', Listening: '倾听', Thinking: '思考', Speaking: '说话', Emotion: '表情预览' };
  let activity = 'Idle', emotionUntil = -Infinity, emotionTimer;
  let controls = { ...neutralPose }, turn = 0, yaw = 0, nodAt = -Infinity, animation = 0, demoAt = -Infinity;
  let nextDrawAt = 0, lastPoseAt, meshPitch = 0, demoStrength = 0;

  function demoActive(now) { return now - demoAt < demoDuration; }

  function draw(now) {
    const dpr = Math.min(devicePixelRatio, 2);
    const w = Math.round(canvas.clientWidth * dpr), h = Math.round(canvas.clientHeight * dpr);
    if (!w || !h) return;
    if (canvas.width !== w) canvas.width = w;
    if (canvas.height !== h) canvas.height = h;
    context.setTransform(1, 0, 0, 1, 0, 0);
    context.clearRect(0, 0, w, h);
    const fit = Math.min(w / width, h / height);
    context.setTransform(fit, 0, 0, fit, (w - fit * width) / 2, (h - fit * height) / 2);

    const state = activity === 'Idle' && now < emotionUntil ? 'Emotion' : activity;
    if (stage.dataset.interaction !== state) {
      stage.dataset.interaction = state;
      stateLabel.textContent = states[state];
    }
    const nodElapsed = now - nodAt;
    const manualNod = nodElapsed >= 0 && nodElapsed < nodDuration;
    const pitch = smoothStep(100, 385, nodElapsed) * (1 - smoothStep(470, nodDuration, nodElapsed));
    const drawPose = controller.sample(controls, state, now, motion.matches);
    const elapsed = clamp(now - (lastPoseAt ?? now - 16), 0, 80);
    lastPoseAt = now;
    const weight = motion.matches ? 1 : 1 - Math.exp(-elapsed / 76);
    if (mesh) {
      const demo = demoActive(now);
      if (!demo && demoAt !== -Infinity) finishDemo();
      const u = demo ? (now - demoAt) / demoDuration : 0;
      const envelope = Math.sin(u * Math.PI) ** 2;
      const turnPhase = clamp(u / .56);
      const sway = Math.sin(turnPhase * 2 * Math.PI) * Math.sin(turnPhase * Math.PI) ** 2;
      const demoNod = u > .57;
      const gestureNod = smoothStep(.60, .71, u) * (1 - smoothStep(.75, .94, u));
      const blink = 1 - smoothStep(0, .027, Math.abs(u - .48));
      const centered = manualNod || demoNod;
      const desiredYaw = centered ? 0 : clamp(turn + drawPose.yaw + 1.18 * sway, -1, 1);
      yaw += (desiredYaw - yaw) * weight;
      const desiredPitch = manualNod ? pitch : demoNod ? gestureNod * .96 : drawPose.pitch;
      meshPitch += (desiredPitch - meshPitch) * weight;
      demoStrength += (envelope - demoStrength) * weight;
      mesh.render(context, {
        ...drawPose,
        yaw,
        pitch: meshPitch,
        roll: (centered ? 0 : drawPose.roll) + .18 * yaw,
        breath: drawPose.breath + .72 * demoStrength,
        hairLeft: drawPose.hairLeft + .65 * sway,
        hairRight: drawPose.hairRight - .59 * sway,
        fringe: drawPose.fringe + .32 * sway,
        blink: Math.max(drawPose.blink, blink),
        form: clamp(drawPose.form + .48 * demoStrength, -1, 1),
      }, fit);
      return;
    }
    yaw += (turn - yaw) * weight;
    for (const [, group, drawLayer] of layers) {
      context.save();
      if (group !== 'body') {
        const headYaw = clamp(yaw + (manualNod ? 0 : drawPose.yaw), -1, 1);
        const headPitch = manualNod ? pitch : drawPose.pitch;
        context.translate(width / 2 + headYaw * 21, 360 + headPitch * 12 - drawPose.breath * 3);
        context.rotate(headYaw * .033 + headPitch * .025 + drawPose.roll * .05);
        context.scale(1 - .08 * Math.abs(headYaw), 1 - .02 * headPitch);
        context.translate(-width / 2, -360);
        if (group === 'feature') context.translate(headYaw * 13, headPitch * 4);
      } else {
        context.translate(width / 2, height);
        context.scale(1 + drawPose.breath * .009, 1 + drawPose.breath * .023);
        context.translate(-width / 2, -height);
      }
      drawLayer(context, drawPose);
      context.restore();
    }
  }

  function paint(now, immediate = false) {
    if (!immediate && now + .8 < nextDrawAt) return;
    const deadline = !immediate && nextDrawAt && now - nextDrawAt < 33 ? nextDrawAt : now;
    nextDrawAt = deadline + 1000 / 60;
    draw(now);
  }
  function render(realtime = false) { paint(performance.now(), !realtime); }
  function animate(now) {
    const motionEnded = (demoAt !== -Infinity && !demoActive(now)) || (nodAt !== -Infinity && now - nodAt >= nodDuration);
    // During speech the media-clock loop already paints each frame.
    if (motionEnded || activity !== 'Speaking') paint(now, motionEnded);
    if (now - nodAt >= nodDuration) nodAt = -Infinity;
    if (!motion.matches || now - nodAt < nodDuration || demoActive(now)) animation = requestAnimationFrame(animate);
    else animation = 0;
  }
  function startMotion() {
    if (!animation) animation = requestAnimationFrame(animate);
  }
  function finishDemo() {
    demoAt = -Infinity;
    motionButton.setAttribute('aria-pressed', 'false');
  }
  function pointHead(target) {
    finishDemo();
    nodAt = -Infinity;
    if (target === 'nod') {
      turn = 0;
      nodAt = performance.now();
      startMotion();
    } else turn = Number(target);
    render();
  }

  const face = {
    apply({ mouth = 0, expression = 0, blink = 0, gaze = {}, mood = moodSelect.value, intensity = 1, responsePose = false, gesture, speechRound = 0 } = {}) {
      const jawOpen = clamp(mouth), smile = clamp(expression) * (1 - jawOpen);
      const gazeX = clamp(gaze.x, -1, 1), gazeY = clamp(gaze.y, -1, 1);
      const target = moods[mood] || moods.calm;
      const strength = clamp(intensity);
      for (const key of Object.keys(target)) controls[key] = neutralPose[key] + (target[key] - neutralPose[key]) * strength;
      controls = { ...controls, mouth: jawOpen, form: clamp(controls.form + (responsePose ? 0 : smile), -1, 1),
        round: clamp(controls.round + jawOpen * speechRound), blink: clamp(blink), gazeX, gazeY, gesture };
      return { jawOpen, smile, blink: controls.blink, gazeLeft: clamp(-gazeX), gazeRight: clamp(gazeX), gazeUp: clamp(gazeY), gazeDown: clamp(-gazeY) };
    },
  };

  stage.dataset.avatarKind = 'layered-2d';
  canvas.setAttribute('aria-label', '二维数字人半身立绘');
  canvas.removeAttribute('aria-describedby');
  canvas.removeAttribute('tabindex');
  for (const control of stage.querySelectorAll('.avatar-view, #view-help, #view-label')) control.hidden = true;
  document.querySelector('#avatar-2d-controls').hidden = false;
  stateLabel.hidden = false;
  for (const button of document.querySelectorAll('[data-head-pose]')) {
    button.addEventListener('click', () => pointHead(button.dataset.headPose));
  }
  if (mesh) {
    motionButton.hidden = false;
    motionButton.addEventListener('click', () => {
      if (demoActive(performance.now())) finishDemo();
      else {
        turn = 0;
        nodAt = -Infinity;
        demoAt = performance.now();
        motionButton.setAttribute('aria-pressed', 'true');
        startMotion();
      }
      render();
    });
  }
  canvas.dataset.renderer = JSON.stringify(mesh?.renderer || { renderer: 'Canvas 2D', vendor: 'Browser', webgl_version: 'N/A' });
  canvas.dataset.avatar = JSON.stringify({ name: manifest.name, version: manifest.version, type: manifest.type, sha256: manifest.sha256, file: source.href });
  const observer = new ResizeObserver(() => render());
  observer.observe(canvas);
  motion.addEventListener('change', startMotion);
  window.addEventListener('pagehide', event => {
    cancelAnimationFrame(animation);
    animation = 0;
    finishDemo();
    clearTimeout(emotionTimer);
    if (!event.persisted) { observer.disconnect(); mesh?.dispose?.(); }
  });
  window.addEventListener('pageshow', () => { if (!motion.matches) startMotion(); });
  if (!motion.matches) startMotion();
  render();
  return {
    face, render,
    setActivity(state) {
      if (activity === state) return;
      activity = state;
      if (state !== 'Idle') {
        emotionUntil = -Infinity;
        clearTimeout(emotionTimer);
      }
      render();
    },
    previewEmotion() {
      if (activity === 'Idle') {
        const now = performance.now();
        emotionUntil = now + 1300;
        clearTimeout(emotionTimer);
        if (motion.matches) emotionTimer = setTimeout(() => render(), 1300);
      }
    },
  };
}
