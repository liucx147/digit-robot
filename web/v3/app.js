import { loadLayeredAvatar } from '../avatar-2d.js';
import { mouthWeights, windowFeatures } from '../mouth-shape.js';

const element = id => document.getElementById(id);
let audio;
let client;
let session;
let micEnabled = false;
let micRequested = false;
const transcriptHistory = [];
const pendingTranscripts = [];
let transcriptCommitted = false;
let trackSource;
let gain;
let analyser;
let connected = false;
let avatar;
let avatarSpeaking = false;
let epoch = 0;
let lastSequence = 0;
let activeTurn;
const responseMoods = { cheerful: 'happy', gentle: 'concerned', calm: 'calm', serious: 'serious' };
let expression;
let pendingAudio;
let audioObserved = false;
let observationFrame;
let lastNonSilent = -Infinity;
let isolatingPreviousAudio = false;
let profiles = [];
let semanticMemory = false;
const voiceAudio = element('voice-audio');

function setConnected(value) {
  connected = value;
  element('connect').disabled = value;
  element('profile').disabled = value;
  element('long-input').disabled = value;
  for (const id of ['microphone', 'stop', 'disconnect', 'send']) {
    element(id).disabled = !value;
  }
}

function setMic(value) {
  micEnabled = value;
  element('microphone').textContent = session?.long_input
    ? (value ? '结束长句' : '开始长句')
    : (value ? '暂停麦克风' : micRequested ? '取消开启' : '打开麦克风');
  element('microphone').setAttribute('aria-pressed', String(value));
}

function setAutomaticMic(current, enabled) {
  micRequested = enabled;
  setMic(false);
  element('status').textContent = enabled ? '已连接，正在开启麦克风…' : '已连接，麦克风已暂停。';
  try {
    current.enableMic(enabled);
  } catch {
    micRequested = false;
    setMic(false);
    element('status').textContent = '已连接。麦克风操作失败，可以重试或发送文字。';
  }
}

function showTranscript(preview = '') {
  const panel = element('transcript');
  const nearBottom = panel.scrollHeight - panel.scrollTop - panel.clientHeight < 8;
  panel.textContent = [...transcriptHistory, ...pendingTranscripts, preview].filter(Boolean).join('\n\n');
  if (nearBottom) panel.scrollTop = panel.scrollHeight;
}

async function withDeadline(promise, milliseconds) {
  let timer;
  try {
    return await Promise.race([
      promise,
      new Promise((_, reject) => {
        timer = setTimeout(() => reject(new Error('连接等待超时')), milliseconds);
      }),
    ]);
  } finally {
    clearTimeout(timer);
  }
}

function bindTrack(track, peer) {
  if (peer?.local || track.kind !== 'audio') return;
  const stream = new MediaStream([track]);
  voiceAudio.muted = true;
  voiceAudio.srcObject = stream;
  trackSource?.disconnect();
  trackSource = audio.createMediaStreamSource(stream);
  trackSource.connect(analyser);
  void voiceAudio.play().catch(() => {
    element('status').textContent = '浏览器暂时禁止音频播放。';
  });
  acknowledgeAudio();
}

async function loadFace() {
  try {
    const manifestURL = new URL('../assets/avatar-lan-manifest.json', import.meta.url);
    const manifest = await readJson(manifestURL);
    if (manifest.type !== 'layered-2d' || [manifest.file, manifest.layerModule].some(
      path => !path || new URL(path, manifestURL).origin !== location.origin
    )) throw new Error('头像清单不匹配');
    element('avatar-stage').hidden = false;
    avatar = await loadLayeredAvatar(element('avatar'), manifest, manifestURL);
    element('avatar-name').textContent = manifest.name;
    element('avatar-status').textContent = '';
  } catch {
    element('avatar-stage').hidden = true;
    element('avatar-status').textContent = '本地头像不可用，仍可使用语音和文字。';
  }
}

function drawFace({ jaw = 0, round = 0, speaking = false, intent } = {}) {
  if (!avatar) return;
  avatar.face.apply({
    mouth: jaw,
    speechRound: jaw ? round / jaw : 0,
    mood: intent ? (responseMoods[intent.style] ?? 'calm') : element('avatar-mood').value,
    intensity: intent?.intensity ?? 1,
    responsePose: Boolean(intent),
  });
  avatar.setActivity(speaking ? 'Speaking' : 'Idle');
  avatar.render(speaking);
}

element('avatar-mood').addEventListener('change', () => { if (!activeTurn || (audioObserved && !avatarSpeaking)) drawFace(); });
void loadFace();

const samples = new Float32Array(512);
function observeAudio() {
  if (!connected) return;
  const audible = gain.gain.value > 0 && Boolean(activeTurn);
  let features = {};
  if (audible || isolatingPreviousAudio) {
    analyser.getFloatTimeDomainData(samples);
    features = windowFeatures(samples, 0, samples.length);
    if (features.rms > 0.008) lastNonSilent = performance.now();
  }
  if (isolatingPreviousAudio) acknowledgeAudio();
  const { jaw, round } = mouthWeights(audible ? features : {});
  if (audible && !audioObserved && jaw > 0.015) {
    audioObserved = true;
    const timestamp = audio.getOutputTimestamp?.();
    client?.sendClientMessage('audio.started', {
      session_id: session.session_id, session_epoch: epoch, utterance_id: activeTurn,
      performance_time_ms: timestamp?.performanceTime || performance.now(),
    });
  }
  if (avatar) {
    const speaking = audible && audioObserved && performance.now() - lastNonSilent < 130;
    if (speaking || avatarSpeaking) {
      drawFace({ jaw, round, speaking, intent: speaking ? expression : undefined });
    }
    avatarSpeaking = speaking;
  }
  observationFrame = requestAnimationFrame(observeAudio);
}

function suspendAudio() {
  if (activeTurn) isolatingPreviousAudio = true;
  if (gain) gain.gain.value = 0;
  activeTurn = undefined;
  pendingAudio = undefined;
  expression = undefined;
  avatarSpeaking = false;
  audioObserved = false;
  drawFace();
}

function acknowledgeAudio() {
  if (!pendingAudio || !client || !trackSource || audio.state !== 'running') return;
  if (isolatingPreviousAudio && performance.now() - lastNonSilent < 80) return;
  client.sendClientMessage('audio.ready', pendingAudio);
  pendingAudio = undefined;
  isolatingPreviousAudio = false;
  gain.gain.value = 1;
}

function serverMessage(message) {
  if (!message || message.session_id !== session?.session_id || message.schema_version !== 1 ||
      message.seq <= lastSequence || message.session_epoch < epoch) return;
  lastSequence = message.seq;
  epoch = message.session_epoch;
  switch (message.type) {
    case 'asr.turn':
      if (typeof message.payload?.text === 'string' && message.payload.text.trim()) {
        transcriptHistory.push(message.payload.text.trim());
        pendingTranscripts.length = 0;
        transcriptCommitted = true;
        showTranscript();
      }
      break;
    case 'asr.input_finished':
      element('microphone').disabled = !connected;
      element('status').textContent = message.payload.ok ? '长句录入已结束。' : '长句转写超时，可以重新录入。';
      break;
    case 'turn.cancelled':
      suspendAudio();
      break;
    case 'expression.ready':
      activeTurn = message.utterance_id;
      audioObserved = false;
      expression = message.payload;
      drawFace({ intent: expression });
      element('reply').textContent = '';
      break;
    case 'audio.expect':
      if (activeTurn === message.utterance_id) {
        const { session_id, session_epoch, utterance_id } = message;
        pendingAudio = { session_id, session_epoch, utterance_id };
        acknowledgeAudio();
      }
      break;
    case 'error':
      element('status').textContent = '当前回复无法播放，请重试。';
      break;
  }
}

async function disconnect() {
  cancelAnimationFrame(observationFrame);
  suspendAudio();
  const old = client;
  const oldSession = session;
  client = undefined;
  session = undefined;
  if (old) await withDeadline(old.disconnect(), 2500).catch(() => {});
  if (oldSession) {
    await fetch(`/v3/sessions/${oldSession.session_id}`, { method: 'DELETE' }).catch(() => {});
  }
  voiceAudio.srcObject = null;
  trackSource?.disconnect();
  trackSource = undefined;
  lastNonSilent = -Infinity;
  isolatingPreviousAudio = false;
  epoch = 0;
  lastSequence = 0;
  micRequested = false;
  setMic(false);
  setConnected(false);
}

window.addEventListener('pagehide', () => {
  if (session) {
    void fetch(`/v3/sessions/${session.session_id}`, { method: 'DELETE', keepalive: true }).catch(() => {});
  }
});

function writeJson(method, data) {
  return { method, headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(data) };
}

async function readJson(path, options) {
  const response = await fetch(path, options);
  if (!response.ok) throw new Error('请求未完成');
  return response.json();
}

async function showProfile() {
  const profileId = element('profile').value;
  const profile = profiles.find(item => item.profile_id === profileId);
  element('profile-preferences').hidden = !profile;
  element('profile-memory').hidden = !profile;
  if (!profile) return;
  element('preferred-name').value = profile.preferences.preferred_name ?? '';
  element('communication-style').value = profile.preferences.communication_style ?? '';
  const { note } = await readJson(`/v3/profiles/${profileId}/note`);
  if (element('profile').value !== profileId) return;
  element('memory-note').value = note ?? '';
}

async function refreshProfiles(selected) {
  const data = await readJson('/v3/profiles');
  profiles = data.profiles;
  semanticMemory = data.semantic_memory;
  const selector = element('profile');
  selector.replaceChildren(
    new Option('匿名', ''),
    ...profiles.map(profile => new Option(profile.display_name, profile.profile_id)),
  );
  selector.value = selected ?? '';
  element('profiles').hidden = false;
  element('profile-status').textContent = semanticMemory ? '' : '已启用本地偏好，语义召回尚未就绪。';
  await showProfile();
}

async function saveMemory(note) {
  const profileId = element('profile').value;
  await readJson(`/v3/profiles/${profileId}/note`, writeJson('PUT', { note }));
  await showProfile();
  element('profile-status').textContent = note ? '已保存授权记忆。' : '已删除记忆。';
}

function profileAction(action) {
  return async event => {
    event.preventDefault();
    try {
      await action();
    } catch {
      element('profile-status').textContent = '档案操作失败，可重试。';
    }
  };
}

element('profile').addEventListener('change', profileAction(showProfile));
element('create-profile').addEventListener('submit', profileAction(async () => {
  const field = element('profile-name');
  const profile = await readJson('/v3/profiles', writeJson('POST', { display_name: field.value }));
  field.value = '';
  await refreshProfiles(connected ? element('profile').value : profile.profile_id);
}));
element('profile-preferences').addEventListener('submit', profileAction(async () => {
  const profileId = element('profile').value;
  await readJson(`/v3/profiles/${profileId}/preferences`, writeJson('PATCH', {
    preferred_name: element('preferred-name').value || null,
    communication_style: element('communication-style').value || null,
  }));
  await refreshProfiles(profileId);
  element('profile-status').textContent = '已保存偏好。';
}));
element('profile-memory').addEventListener('submit', profileAction(async () => {
  await saveMemory(element('memory-note').value.trim() || null);
}));
element('clear-memory').addEventListener('click', profileAction(() => saveMemory(null)));
void refreshProfiles().catch(() => {});

element('connect').addEventListener('click', async () => {
  element('connect').disabled = true;
  element('long-input').disabled = true;
  element('status').textContent = '正在连接本地模型服务…';
  try {
    if (!audio) {
      audio = new AudioContext();
      analyser = audio.createAnalyser();
      analyser.fftSize = 512;
      gain = audio.createGain();
      gain.gain.value = 0;
      analyser.connect(gain).connect(audio.destination);
    }
    await audio.resume();
    const health = await fetch('/v3/health').then(response => response.json());
    if (health.status !== 'ready') {
      throw new Error('本地模型未就绪');
    }
    const { PipecatClient, SmallWebRTCTransport } = await import('../dist/v3-sdk.js');
    const profileId = element('profile').value || null;
    const longInput = element('long-input').checked;
    const response = await fetch('/v3/sessions', writeJson('POST', { profile_id: profileId, long_input: longInput }));
    if (response.status === 409) throw new Error('另一个页面的语音会话仍在使用，请先断开。');
    if (!response.ok) throw new Error('无法建立会话');
    session = await response.json();
    if (longInput && !session.long_input) throw new Error('当前语音服务尚未启用长句录入。');
    transcriptHistory.length = 0;
    pendingTranscripts.length = 0;
    transcriptCommitted = false;
    showTranscript();
    const current = new PipecatClient({
      transport: new SmallWebRTCTransport({ iceServers: [] }),
      enableMic: false,
      enableCam: false,
      callbacks: {
        onTrackStarted: (track, peer) => {
          if (client !== current) return;
          if (peer?.local && track.kind === 'audio' && !session.long_input) {
            if (micRequested) {
              setMic(true);
              element('status').textContent = '已连接，正在倾听。';
            } else if (connected) {
              current.enableMic(false);
            }
            return;
          }
          bindTrack(track, peer);
        },
        onTrackStopped: (track, peer) => {
          if (client === current && !session.long_input && peer?.local && track.kind === 'audio' && micEnabled) {
            micRequested = false;
            setMic(false);
            element('status').textContent = '已连接，麦克风已暂停。';
          }
        },
        onDeviceError: error => {
          if (client !== current || session.long_input || !error.devices?.includes('mic')) return;
          micRequested = false;
          setMic(false);
          const reason = {
            permissions: '请允许麦克风权限',
            'in-use': '麦克风被占用',
            'not-found': '未找到麦克风',
          }[error.type] || '麦克风暂时不可用';
          element('status').textContent = `已连接。${reason}，可以重试或发送文字。`;
        },
        onDisconnected: () => {
          if (client === current && connected) {
            void disconnect();
            element('status').textContent = '连接已断开。';
          }
        },
        onUserTranscript: data => {
          if (client !== current || transcriptCommitted) return;
          if (data.final && data.text.trim()) {
            pendingTranscripts.push(data.text.trim());
            showTranscript();
          } else {
            showTranscript(data.text);
          }
        },
        onBotTtsText: data => {
          if (client === current) element('reply').textContent += data.text;
        },
        onServerMessage: message => {
          if (client === current) serverMessage(message);
        },
        onUserStartedSpeaking: () => {
          if (client !== current) return;
          transcriptCommitted = false;
          suspendAudio();
          if (micEnabled && !session.long_input) element('status').textContent = '正在听你说话…';
        },
        onUserStoppedSpeaking: () => {
          if (client === current && micEnabled && !session.long_input) {
            element('status').textContent = '正在理解刚才的话…';
          }
        },
        onBotStartedSpeaking: () => {
          if (client === current && micEnabled && !session.long_input) {
            element('status').textContent = '正在回复…';
          }
        },
        onBotStoppedSpeaking: () => {
          if (client === current && micEnabled && !session.long_input) {
            element('status').textContent = '已连接，正在倾听。';
          }
        },
        onError: () => {
          if (client === current) element('status').textContent = '语音服务出错，可断开后重试。';
        },
      },
    });
    client = current;
    await withDeadline(current.connect({
      webrtcUrl: new URL(session.webrtc_url, location.href).href,
    }), 25_000);
    setConnected(true);
    setMic(false);
    observationFrame = requestAnimationFrame(observeAudio);
    if (session.long_input) {
      element('status').textContent = '已连接。可开始长句或发送文字。';
    } else {
      setAutomaticMic(current, true);
    }
  } catch (error) {
    await disconnect();
    element('status').textContent = `连接失败。${error.message}`;
  }
});

element('microphone').addEventListener('click', async () => {
  const current = client;
  if (!current) return;
  if (!session.long_input) {
    setAutomaticMic(current, !micRequested);
    return;
  }
  const button = element('microphone');
  button.disabled = true;
  try {
    const enabled = !micEnabled;
    await current.enableMic(enabled);
    if (client !== current) return;
    setMic(enabled);
    if (enabled && session.long_input) {
      transcriptCommitted = false;
      showTranscript();
      element('status').textContent = '正在录入长句，说完后点击结束长句。';
    } else if (session.long_input) {
      current.sendClientMessage('asr.finish');
      element('status').textContent = '正在完成长句转写…';
      return; // The service re-enables recording after releasing the current input.
    }
  } catch {
    if (client === current) element('status').textContent = '麦克风操作失败，可重试。';
  }
  if (client === current) button.disabled = !connected;
});

element('text-form').addEventListener('submit', async event => {
  event.preventDefault();
  const field = element('text');
  const text = field.value.trim();
  if (!client || !text) return;
  element('reply').textContent = '';
  try {
    await client.sendText(text);
    field.value = '';
  } catch {
    element('status').textContent = '发送失败。';
  }
});

element('stop').addEventListener('click', () => {
  if (!client) return;
  suspendAudio();
  client.sendClientMessage('stop');
});

element('disconnect').addEventListener('click', async () => {
  await disconnect();
  element('status').textContent = '连接已断开。';
});
