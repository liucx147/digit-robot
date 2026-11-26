import { mapLanView } from './lan-views.js';

// Artwork-space landmarks for the original portrait. Facial features are
// composed first so the mesh deforms them together with the surrounding skin.
function shape(ctx, definition, fill, stroke, width = 2.5) {
  const path = new Path2D(definition);
  if (fill) { ctx.fillStyle = fill; ctx.fill(path); }
  if (stroke) {
    ctx.strokeStyle = stroke;
    ctx.lineWidth = width;
    ctx.lineCap = 'round';
    ctx.stroke(path);
  }
  return path;
}

function mouthSkin(image, { x: center, y: lip, span }) {
  const plate = document.createElement('canvas');
  plate.width = Math.ceil((span + 24) * 2);
  plate.height = 84;
  const x = center - Math.floor(plate.width / 2), y = lip - 35;
  const ctx = plate.getContext('2d', { willReadFrequently: true });
  ctx.drawImage(image, -x, -y);
  const { width, height } = plate;
  const texture = ctx.getImageData(0, 0, width, height);
  const pixels = texture.data;
  const isSkin = index => pixels[index] > 181 && pixels[index + 1] > 127
    && pixels[index + 2] > 85 && pixels[index + 3] > 220;
  for (let row = 1; row < height - 1; row++) {
    const ratio = row / (height - 1);
    for (let col = 0; col < width; col++) {
      const index = (row * width + col) * 4;
      let upper = col * 4, lower = ((height - 1) * width + col) * 4;
      const radius = Math.hypot((col - width / 2) / (width / 2), (row - height / 2) / (height / 2));
      const feather = Math.max(0, Math.min(1, (1 - radius) / .19));
      const onLips = Math.abs(x + col - center) <= span + 3 && Math.abs(y + row - lip) < 22;
      if (!onLips && !isSkin(index)) { pixels[index + 3] = 0; continue; }
      // At an oblique angle a sample row can cross the jaw outline into hair.
      // Fill only the mouth area and use whichever boundary still shows skin.
      if (!isSkin(upper)) upper = isSkin(lower) ? lower : Math.floor(width / 2) * 4;
      if (!isSkin(lower)) lower = upper;
      for (let channel = 0; channel < 3; channel++) {
        pixels[index + channel] = pixels[upper + channel] * (1 - ratio) + pixels[lower + channel] * ratio;
      }
      pixels[index + 3] = 255 * feather * feather * (3 - 2 * feather);
    }
  }
  // The rows used as colour samples are outside the visible feathered area.
  for (let col = 0; col < width; col++) {
    pixels[col * 4 + 3] = 0;
    pixels[((height - 1) * width + col) * 4 + 3] = 0;
  }
  ctx.putImageData(texture, 0, 0);
  return brush => brush.drawImage(plate, x, y);
}

function animateMouth(ctx, pose, drawSkin, mouth) {
  if (!pose.mouthMix) return;
  ctx.save();
  ctx.globalAlpha = pose.mouthMix;
  drawSkin(ctx);
  ctx.translate(mouth.x, mouth.y);
  ctx.scale(mouth.span / 56, .95);
  ctx.translate(-598, -712);
  const span = 56 + pose.form * 7 - pose.round * 12;
  const center = 598, corner = 712 - pose.form * 12;
  const bottom = 719 + pose.mouth * 65;
  const upper = `M${center-span} ${corner} Q598 ${719 - pose.mouth * 15} ${center+span} ${corner}`;
  if (pose.cavityMix < 1) {
    ctx.globalAlpha = pose.mouthMix * (1 - pose.cavityMix);
    shape(ctx, upper, null, '#8b5145', 3.6);
  }
  if (pose.cavityMix > 0) {
    ctx.globalAlpha = pose.mouthMix * pose.cavityMix;
    const opening = shape(ctx, upper + ` Q598 ${bottom} ${center-span} ${corner} Z`, '#612f34', '#8e5047', 2.7);
    ctx.clip(opening);
    shape(ctx, upper + ` Q598 ${723 - pose.mouth * 6} ${center-span} ${corner} Z`, '#fff1df');
    shape(ctx, `M565 ${bottom-23} Q597 ${bottom-55} 631 ${bottom-23} Q598 ${bottom-5} 565 ${bottom-23} Z`, '#d98282');
  }
  ctx.restore();
}

const scale = .82, width = 984, height = 1076, bodyY = 738;

function createHead(image, mouth) {
  const head = document.createElement('canvas');
  head.width = width;
  head.height = 795;
  const brush = head.getContext('2d');
  const edge = brush.createLinearGradient(0, bodyY, 0, head.height);
  edge.addColorStop(0, '#0000');
  edge.addColorStop(1, '#000f');
  const channels = ['mouth', 'form', 'round'];
  const drawSkin = mouthSkin(image, mouth);
  let last;

  function updateFace(pose) {
    if (last && channels.every(key => Math.abs(last[key] - pose[key]) < .002)) return false;
    brush.setTransform(1, 0, 0, 1, 0, 0);
    brush.clearRect(0, 0, head.width, head.height);
    brush.drawImage(image, 0, 0, width, height);
    brush.setTransform(scale, 0, 0, scale, 0, 0);
    animateMouth(brush, pose, drawSkin, mouth);
    // A soft neck overlap keeps the independently moving head and coat joined.
    brush.setTransform(1, 0, 0, 1, 0, 0);
    brush.globalCompositeOperation = 'destination-out';
    brush.fillStyle = edge;
    brush.fillRect(0, bodyY, width, head.height - bodyY);
    brush.globalCompositeOperation = 'source-over';
    last = { ...pose };
    return true;
  }
  return { canvas: head, updateFace };
}

async function loadImage(source) {
  const image = new Image();
  image.src = source.href;
  await image.decode();
  if (image.naturalWidth !== 1199 || image.naturalHeight !== 1312) throw Error('岚的模型贴图尺寸不符');
  return image;
}

export async function loadArtwork(source) {
  const [image, left, right] = await Promise.all([
    loadImage(source),
    loadImage(new URL('lan-left.png', source)),
    loadImage(new URL('lan-right.png', source)),
  ]);
  const body = document.createElement('canvas');
  body.width = width;
  body.height = height - bodyY;
  body.getContext('2d').drawImage(image, 0, -bodyY, width, height);
  const front = createHead(image, { x: 598, y: 712, span: 56 });
  const views = [createHead(left, { x: 433, y: 706, span: 46 }),
    createHead(right, { x: 756, y: 707, span: 50 })].map((view, side) => ({
    ...view, mapPoint: (x, y) => mapLanView(x, y, side, scale),
  }));

  return { rig: { width, height, updateFace: front.updateFace, views, head: [492, 430, 1], neckJoin: [638, 724],
    eyes: [[382, 434, 83, 61], [580, 432, 84, 61]], parts: [
    { kind: 2, canvas: body, x: 0, y: bodyY },
    { kind: 3, canvas: front.canvas, x: 0, y: 0 },
  ] } };
}
