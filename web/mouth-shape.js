// Spectral mouth shaping from decoded PCM. ZCR is a cheap brightness proxy:
// higher values favour spread vowels, lower values favour rounded ones.
export function windowFeatures(samples, start, length) {
  if (!samples || length <= 0) return { rms: 0, zeroCrossingRate: 0 };
  let energy = 0, crossings = 0;
  let previous = samples[start] || 0;
  for (let i = start; i < start + length; i++) {
    const value = samples[i] || 0;
    energy += value * value;
    if ((value >= 0) !== (previous >= 0)) crossings++;
    previous = value;
  }
  return { rms: Math.sqrt(energy / length), zeroCrossingRate: crossings / length };
}

export function mouthWeights({ rms = 0, zeroCrossingRate = 0, noiseFloor = .008 } = {}) {
  const clamp = value => Number.isFinite(value) ? Math.max(0, Math.min(1, value)) : 0;
  const jaw = clamp((rms - noiseFloor) * 6);
  const wide = clamp(jaw * clamp((zeroCrossingRate - .06) * 15));
  const round = clamp(jaw * clamp((.03 - zeroCrossingRate) * 40));
  return { jaw, wide, round };
}
