const { test } = require('node:test');
const assert = require('node:assert/strict');
const path = require('node:path');
const { publicBrowser } = require('./browser-fixture.cjs');

test('V3 renders Lan and drives the mouth with played audio, closing it on stop', async t => {
  const { browser, baseURL, close } = await publicBrowser(path.resolve(__dirname, '..'));
  t.after(close);
  const page = await browser.newPage({ reducedMotion: 'reduce' });
  const errors = [];
  page.on('pageerror', error => errors.push(error.message));
  await page.route('**/v3/health', route => route.fulfill({ json: { status: 'ready' } }));
  await page.route('**/v3/profiles', route => route.fulfill({ json: { profiles: [] } }));
  await page.route('**/v3/sessions', route => route.fulfill({
    json: { session_id: 'test', webrtc_url: '/v3/offer' },
  }));
  // Stand in for the live WebRTC peer, with real audio going through the page's audio graph.
  await page.route('**/dist/v3-sdk.js', route => route.fulfill({
    contentType: 'text/javascript',
    body: `
      export class SmallWebRTCTransport {}
      export class PipecatClient {
        constructor({ callbacks }) { this.callbacks = callbacks; }
        async connect() {
          this.context = new AudioContext();
          const output = this.context.createMediaStreamDestination();
          const recordedSpeech = await fetch('/assets/nihao-cc0.wav').then(response => response.arrayBuffer());
          const source = this.context.createBufferSource();
          source.buffer = await this.context.decodeAudioData(recordedSpeech);
          source.loop = true;
          source.connect(output);
          source.start();
          this.callbacks.onTrackStarted(output.stream.getAudioTracks()[0], { local: false });
          this.emit('session.ready', { avatar: { asset_id: 'solid-v2' } });
        }
        emit(type, payload) {
          this.callbacks.onServerMessage({ schema_version: 1, session_id: 'test',
            session_epoch: 0, seq: this.seq = (this.seq ?? 0) + 1, utterance_id: 'turn', type, payload });
        }
        async sendText() {
          this.emit('expression.ready', { style: 'cheerful', intensity: 1, weights: { smile: .44 } });
          this.emit('audio.expect', {});
        }
        sendClientMessage(name) {
          if (name === 'audio.started') window.heardV3Audio = true;
        }
        enableMic(enable) {
          const notify = enable ? 'onTrackStarted' : 'onTrackStopped';
          this.callbacks[notify]({ kind: 'audio' }, { local: true });
        }
      }
    `,
  }));
  await page.goto(baseURL + '/v3.html');
  const avatar = page.getByLabel('二维数字人半身立绘');
  await avatar.waitFor({ timeout: 5000 });
  assert.equal(JSON.parse(await avatar.getAttribute('data-avatar')).version, 'lan-2d-v2');
  const frame = () => avatar.evaluate(canvas => canvas.toDataURL());
  const idle = await frame();
  await page.getByLabel('预览表情').selectOption('sad');
  assert.notEqual(await frame(), idle);
  await page.getByLabel('预览表情').selectOption('calm');
  await page.getByRole('button', { name: '连接', exact: true }).click();
  await page.getByRole('button', { name: '暂停麦克风', exact: true }).waitFor();
  await page.getByLabel('发送文字').fill('你好');
  await page.getByRole('button', { name: '发送', exact: true }).click();
  await page.waitForFunction(() => window.heardV3Audio && document.querySelector('#avatar-stage').dataset.interaction === 'Speaking');
  assert.notEqual(await frame(), idle);
  await page.getByRole('button', { name: '停止回复' }).click();
  await page.waitForFunction(() => document.querySelector('#avatar-stage').dataset.interaction === 'Idle');
  assert.equal(await frame(), idle);
  assert.deepEqual(errors, []);
});
