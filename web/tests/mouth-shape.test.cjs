const { test } = require('node:test');
const assert = require('node:assert/strict');
const load = () => import('../mouth-shape.js');

function sine(frequency, rate = 48000, length = 960) {
  const samples = new Float32Array(length);
  for (let i = 0; i < length; i++) samples[i] = Math.sin(2 * Math.PI * frequency * i / rate) * .3;
  return samples;
}

test('silence produces closed weights', async () => {
  const { windowFeatures, mouthWeights } = await load();
  const features = windowFeatures(new Float32Array(960), 0, 960);
  assert.deepEqual(mouthWeights(features), { jaw: 0, wide: 0, round: 0 });
});

test('bright audio favours the spread shape', async () => {
  const { windowFeatures, mouthWeights } = await load();
  const weights = mouthWeights(windowFeatures(sine(2400), 0, 960));
  assert.ok(weights.jaw > .5, `jaw=${weights.jaw}`);
  assert.ok(weights.wide > weights.round, JSON.stringify(weights));
});

test('low audio favours the rounded shape', async () => {
  const { windowFeatures, mouthWeights } = await load();
  const weights = mouthWeights(windowFeatures(sine(180), 0, 960));
  assert.ok(weights.jaw > .5, `jaw=${weights.jaw}`);
  assert.ok(weights.round > weights.wide, JSON.stringify(weights));
});

test('weights stay inside the unit range', async () => {
  const { windowFeatures, mouthWeights } = await load();
  for (const frequency of [100, 400, 900, 3000, 8000]) {
    const weights = mouthWeights(windowFeatures(sine(frequency), 0, 960));
    for (const value of Object.values(weights)) assert.ok(value >= 0 && value <= 1, `${frequency}: ${JSON.stringify(weights)}`);
  }
});

test('zero crossing rate separates bright and dark tones', async () => {
  const { windowFeatures } = await load();
  const bright = windowFeatures(sine(2400), 0, 960).zeroCrossingRate;
  const dark = windowFeatures(sine(180), 0, 960).zeroCrossingRate;
  assert.ok(bright > dark * 4, `bright=${bright} dark=${dark}`);
});
