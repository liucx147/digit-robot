export const clamp = (value, min = 0, max = 1) =>
  Number.isFinite(value) ? Math.max(min, Math.min(max, value)) : 0;
const mix = (previous, target, dt, speed) => previous + (target - previous) * (1 - Math.exp(-dt / speed));
export function smoothStep(start, end, value) {
  const progress = clamp((value - start) / (end - start));
  return progress * progress * (3 - 2 * progress);
}

export function blendFace(pose) {
  return {
    ...pose,
    mouthMix: smoothStep(.004, .24, Math.max(pose.mouth, Math.abs(pose.form), pose.round * .6)),
    cavityMix: smoothStep(.012, .19, pose.mouth),
  };
}

export const neutralPose = {
  eye: 1, browLift: 0, browTilt: 0, asymmetry: 0, form: 0, round: 0,
  mouth: 0, blink: 0, gazeX: 0, gazeY: 0, hair: 0,
};

// The clock is the decoded audio's media time. Quiet samples release gradually
// but a real pause always returns to exactly zero within 80 ms.
export function createLipEnvelope() {
  let level, ceiling, previousAt, voicedAt, voicedLevel;
  function reset() {
    level = 0;
    ceiling = .12;
    previousAt = null;
    voicedAt = -Infinity;
    voicedLevel = 0;
  }
  reset();
  return {
    reset,
    sample(rms, at) {
      if (previousAt !== null && (at < previousAt || at - previousAt > 220)) reset();
      const dt = previousAt === null ? 16 : at - previousAt;
      previousAt = at;
      const voiced = rms >= .009;
      if (!voiced) {
        level = voicedLevel * (1 - smoothStep(0, 80, at - voicedAt));
        return Number.isFinite(at - voicedAt) ? level : 0;
      }
      voicedAt = at;
      ceiling = Math.max(.055, rms * 1.25, mix(ceiling, .055, dt, 2100));
      const target = .97 * Math.pow(clamp((rms - .007) / (ceiling - .007)), .72);
      level = mix(level, target, dt, target > level ? 25 : 59);
      voicedLevel = level;
      return level;
    },
  };
}

const expressions = ['eye', 'browLift', 'browTilt', 'asymmetry', 'form', 'round'];
const noMotion = { yaw: 0, pitch: 0, roll: 0, breath: 0, hairLeft: 0, hairRight: 0, fringe: 0 };

export function createPerformance(random = Math.random) {
  let startedAt, earlier, previousState, stateAt, nextBlink, nextLook;
  let look = { x: 0, y: 0 }, blended = { ...neutralPose, ...noMotion };
  let syllableAt = -Infinity, lastNod = -Infinity, lastMouth = 0, gesture = 0;

  return {
    sample(input, state, now, reduced = false) {
      if (earlier === undefined) {
        startedAt = earlier = now;
        nextBlink = now + 1000 + random() * 2100;
        nextLook = now + 900 + random() * 1800;
      }
      const dt = clamp(now - earlier, 0, 80);
      earlier = now;
      if (state !== previousState) { stateAt = now; previousState = state; }
      if (reduced) {
        blended = { ...input, ...noMotion };
        return blended;
      }

      for (const key of expressions) blended[key] = mix(blended[key], input[key], dt, 115);
      if (now >= nextBlink + 160) nextBlink = now + 2400 + random() * 3900;
      const blinkPhase = clamp((now - nextBlink) / 152);
      const blink = Math.max(input.blink, Math.sin(Math.PI * blinkPhase));
      if (now >= nextLook) {
        look = { x: (random() - .5) * .28, y: (random() - .5) * .18 };
        nextLook = now + 1250 + random() * 2350;
      }
      const camera = Math.abs(input.gazeX) + Math.abs(input.gazeY) > .06;
      const thinking = state === 'Thinking';
      const glance = thinking ? Math.min(1, (now - stateAt) / 320) : 0;
      const eyeX = camera ? input.gazeX * .94 : look.x + glance * .26;
      const eyeY = camera ? input.gazeY * .94 : look.y + glance * .19;
      blended.gazeX = mix(blended.gazeX, eyeX, dt, 105);
      blended.gazeY = mix(blended.gazeY, eyeY, dt, 105);
      if (state === 'Speaking' && input.mouth > .31 && lastMouth <= .31 && now - lastNod > 1650) {
        syllableAt = lastNod = now;
        gesture = input.gesture ?? .42;
      }
      lastMouth = input.mouth;
      if (state !== 'Speaking') syllableAt = -Infinity;
      const nod = Math.sin(Math.PI * clamp((now - syllableAt) / 520)) * gesture;
      const t = (now - startedAt) / 1000;
      const lean = state === 'Listening' ? .15 : thinking ? -.18 : 0;
      const yaw = Math.sin(t * 1.36) * .18 + blended.gazeX * .20;
      blended.yaw = mix(blended.yaw, yaw, dt, 220);
      blended.pitch = mix(blended.pitch, nod + lean + .07 * Math.sin(t * 1.8), dt, 130);
      blended.roll = .22 * blended.yaw + .13 * Math.sin(t * .98);
      blended.breath = .5 * Math.sin(t * 1.43);
      blended.hairLeft = .24 * Math.sin(t * 2.22) - blended.yaw * .32;
      blended.hairRight = .22 * Math.sin(t * 1.94 + .7) - blended.yaw * .27;
      blended.fringe = (blended.hairLeft + blended.hairRight) * .44;
      blended.hair = input.hair + blended.hairLeft;
      blended.mouth = input.mouth;
      blended.blink = blink;
      return blended;
    },
  };
}
