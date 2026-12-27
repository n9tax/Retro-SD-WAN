#!/usr/bin/env bash
# Fetch the voice that speaks typed greetings: piper (MIT) and the "ljspeech" voice,
# made from public domain recordings. It runs on the server, offline. -> dist/voice.tar.gz
set -euo pipefail
cd "$(dirname "$0")/../.."
mkdir -p dist; work=$(mktemp -d); trap 'rm -rf "$work"' EXIT
mkdir "$work/tts"
curl -fsSL https://github.com/rhasspy/piper/releases/download/2023.11.14-2/piper_linux_x86_64.tar.gz | tar -C "$work/tts" -xz
v=https://huggingface.co/rhasspy/piper-voices/resolve/v1.0.0/en/en_US/ljspeech/medium/en_US-ljspeech-medium.onnx
curl -fsSL -o "$work/tts/voice.onnx" $v
curl -fsSL -o "$work/tts/voice.onnx.json" $v.json
# men for the time and temperature line; all three are public domain (CC0) too
mkdir "$work/tts/voices"
for n in bryce john joe; do
  v=https://huggingface.co/rhasspy/piper-voices/resolve/v1.0.0/en/en_US/$n/medium/en_US-$n-medium.onnx
  curl -fsSL -o "$work/tts/voices/$n.onnx" $v
  curl -fsSL -o "$work/tts/voices/$n.onnx.json" $v.json
done
chmod -R go+rX "$work/tts"
tar -C "$work" -czf dist/voice.tar.gz tts
echo dist/voice.tar.gz
