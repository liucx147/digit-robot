# V3 全本地运行与验收

运行入口为 `scripts/run-v3.sh`，页面由 V3 FastAPI 在 `127.0.0.1:8093` 提供。每个会话连接 SmallWebRTC、Silero 和 Smart Turn、Qwen3-ASR、授权 Mem0、Qwen3.5 和 Qwen3-TTS。V3 页面使用本地二维角色「岚」，将 `expression.ready` 的回复风格和强度映射为表情，从浏览器实际接收并播放的音频计算嘴部开合。进入页面即可预览表情、转头和点头。首轮以关闭 Eager 的常规路径运行。

## 准备部署包

- Python 3.12。为 `asr`、`omni`、`runtime` 创建三个独立环境，分别安装 [ASR](../../requirements/v3-asr.txt)、[LLM 和 TTS](../../requirements/v3-omni.txt)、[Pipecat](../../requirements/v3-runtime.txt) 依赖。Omni 0.20.0 发布包默认使用 CUDA 13.0，核对驱动和 GPU 资源。
- 将三套 Qwen 权重放入 `V3_MODELS` 下对应的模型目录。安装 [Mem0](../../requirements/v3-memory.txt) 到 runtime，并把 BGE 中文嵌入模型预置为 Sentence Transformers 格式。测试使用 `BAAI/bge-small-zh-v1.5` 提交 `7999e1d3359715c523056ef9478215996d62a620`。向量库是进程内持久化 Qdrant。
- 在构建机运行 `cd web/v3 && npm ci && npm run build`。部署时随仓库 Web 目录交付 `web/dist/v3-sdk.js` 和 `web/assets/avatar-lan-manifest.json` 对应的本地角色资源，运行时不安装 Node 包。

## 运行

```bash
export V3_ENVS=/absolute/path/to/envs
export V3_MODELS=/absolute/path/to/models
bash scripts/run-v3.sh asr
bash scripts/run-v3.sh llm
bash scripts/run-v3.sh tts
bash scripts/run-v3.sh runtime --memory-model /absolute/path/to/bge-small-zh-v1.5
```

各进程分别启动，按日志和回环健康检查就绪后再启动下一项。5090 起始分配为 ASR 16%、LLM 42%、TTS talker 21%、TTS codec 12%，由启动脚本中对应环境变量覆盖。按实测的显存峰值与模型首块结果定参。浏览器在本机打开 `http://127.0.0.1:8093/`。确认 `GET /v3/health` 的 `stt`、`llm`、`tts` 均为 true。模型接口只绑定回环地址。

健康检查就绪后用实际语音预热。首次推理可能继续触发 CUDA 初始化，冷启动轮次应另行记录。5090 实测配置使用 96 ms 的 Silero 静音判定，Smart Turn 以 0.80 的置信门槛确认结束，并保留 800 ms 的静音兜底。

点击「连接」并允许麦克风后可以连续交谈。短句由 Smart Turn 和停顿判断收尾。累计说话达到 2.5 秒后，系统会给自然停顿留出约 2.5 至 3.2 秒。会话转写按顺序保留已经提交的内容，识别中的文字显示在末尾。页面可暂停麦克风、停止回复或断开会话。需要手动提交整段录音时，可以在连接前展开「语音选项」。

当前自动模式在短句确认结束时至少观察 750 ms 静音，静音兜底为 1.15 秒。WebRTC 静音帧停止到达时，仍按停顿计时触发最终转写。最终转写达到 60 个字符时使用适合长发言的回复规则。

为兼容对单个识别流设有一分钟上限的服务，录入超过 55 秒后优先在停顿处分段，连续说话达到 58 秒则带一秒重叠继续识别。各段按顺序合并，保留原始分段结果。语音停顿确认后才提交一条完整转写给对话模型。

默认的 Qwen3-TTS 路径使用 Vivian。首条可播放回复的表达意图确定该连接的语气，后续沿用。每条回答的文本完成后提交一次合成请求，收到 PCM 块即可播放。TTS 首块使用两个 codec 帧，每次合成起始最多裁去 60 ms 全零样本。表情仍按当前回复意图驱动。

### CosyVoice3 双向流式试验

另设本地 CosyVoice3 服务，使用 [CosyVoice](https://github.com/FunAudioLLM/CosyVoice) 及其 Matcha-TTS 子模块、`Fun-CosyVoice3-0.5B-2512` 权重和一份固定的参考音频。CosyVoice 安装在 TTS 环境中，Pipecat 环境只需现有 WebSocket 依赖。用本地模型目录启动服务，`PYTHONPATH` 包含本项目的 `src`、CosyVoice 仓库及 `third_party/Matcha-TTS`。

5090 试跑使用 CosyVoice `074ca6dc9e80a2f424f1f74b48bdd7d3fea531cc`、PyTorch 2.11、TorchAudio 2.11 和 TorchCodec 0.17。TorchCodec 读取参考 WAV 时使用系统 FFmpeg 共享库。

```bash
HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1 \
python -m digit_robot.v3.bistream_server --model /absolute/path/to/Fun-CosyVoice3-0.5B-2512 \
  --reference /absolute/path/to/reference.wav --port 8101
bash scripts/run-v3.sh runtime --eager-turns --tts-bistream --tts-url http://127.0.0.1:8101 \
  --memory-model /absolute/path/to/bge-small-zh-v1.5
```

Pipecat 按 token 转发文本。一个回复使用一个 WebSocket 和一次模型生成，首个可用音频块立即排入该轮音频上下文。文本结束后发送结束标记；收到打断时关闭该轮连接。音色参考和语气在该轮开始时确定，标点继续参与停顿生成。

复测 Eager 停句时，给 `runtime` 增加 `--eager-turns`。句中停顿可触发本地 LLM 提前生成候选回复。Pipecat 的 `SpeculationGate` 等待 Smart Turn 和 ASR 最终转写确认，只有候选所用转写与最终转写完全一致时才释放。用户续说或最终转写变化时撤回候选。Silero 和 Smart Turn 的阈值沿用上面的实测配置。

当前入口为单操作员本地配置，浏览器可选择匿名或本地档案。用户明确保存的称呼和交流偏好即刻生效，授权记忆条目通过 Mem0 后台召回供后续相关轮次使用。匿名会话无需记忆服务。档案数据默认写入 `runs/v3/`。

SSH 端口转发可以检查 5090 的页面和 API。异地浏览器的 RTC 媒体另需可达的媒体路径。同机运行直接使用主机 ICE 候选。正式验收采用已冻结的同机或验收局域网。

## 首音频验收

使用独立采集记录，按共同采样时钟标注最后一个有效用户语音样本和第一个有意义的客户端输出样本。每个预期应答均需一行。无法配对的轮次使用 `null`，保留在失败分母。输入 JSON 的字段为 `sample_rate`、`rounds[].utterance_id`、`rounds[].last_input_sample`、`rounds[].first_output_sample`。

```bash
PYTHONPATH=src python -m digit_robot.v3.acceptance annotated-capture.json
```

至少 200 轮后按最近秩计算，P95 ≤ 1000 ms 才通过。浏览器记录的 Web Audio 时间和服务端 TTS 首 PCM 仅供分段定位，设备实播依据独立录音。模型替身测试与 WebRTC 接收样本用于开发联调。

[RTX 5090 的实播记录](../../reports/v3/2026-11-24/README.md)包含短句与长停顿样本、录音标注和逐轮指标。
