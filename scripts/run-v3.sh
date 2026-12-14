#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")/.."
export PYTHONPATH="$PWD/src"
export HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1 HF_DATASETS_OFFLINE=1
export VLLM_NO_USAGE_STATS=1 HF_HUB_DISABLE_TELEMETRY=1
export NO_PROXY=127.0.0.1,localhost,::1 no_proxy=127.0.0.1,localhost,::1

envs=${V3_ENVS:?Set V3_ENVS to the directory containing runtime, asr and omni environments}
models=${V3_MODELS:?Set V3_MODELS to the directory containing the three Qwen models}
case "${1:-}" in
    asr)
        exec "$envs/asr/bin/python" -m digit_robot.v3.asr_server \
            --model "$models/Qwen3-ASR-0.6B" --chunk-seconds "${V3_ASR_CHUNK_SECONDS:-0.24}" \
            --gpu-memory "${V3_ASR_GPU_MEMORY:-0.16}" --max-streams "${V3_ASR_MAX_STREAMS:-1}"
        ;;
    llm)
        exec "$envs/omni/bin/vllm" serve "$models/Qwen3.5-4B" \
            --served-model-name digit-llm --host 127.0.0.1 --port 8090 \
            --language-model-only --max-model-len 2048 --max-num-seqs 1 \
            --gpu-memory-utilization "${V3_LLM_GPU_MEMORY:-0.42}"
        ;;
    tts)
        printf -v overrides '{"0":{"gpu_memory_utilization":%s,"max_num_seqs":1},"1":{"gpu_memory_utilization":%s}}' \
            "${V3_TTS_TALKER_GPU_MEMORY:-0.21}" "${V3_TTS_CODEC_GPU_MEMORY:-0.12}"
        exec "$envs/omni/bin/vllm" serve "$models/Qwen3-TTS-12Hz-1.7B-CustomVoice" \
            --omni --served-model-name digit-tts --host 127.0.0.1 --port 8091 \
            --async-chunk --stage-overrides "$overrides"
        ;;
    runtime)
        shift
        exec "$envs/runtime/bin/python" -m digit_robot.v3.server "$@"
        ;;
    *)
        printf 'Usage: bash scripts/run-v3.sh {asr|llm|tts|runtime}\n' >&2
        exit 2
        ;;
esac
