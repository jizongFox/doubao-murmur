.PHONY: install run test clean deb flatpak-build flatpak-install local-model streaming-model gpu-env gpu-server

# Install Python dependencies
install:
	pip3 install --user -e ".[dev]"

# Run the app
run:
	PYTHONPATH=src python3 -m doubao_murmur

# Run tests
test:
	PYTHONPATH=src python3 -m pytest tests/ -v

# Build a native Debian/Ubuntu package
deb:
	sh ./debian/build.sh

# Build Flatpak (uses the org.flatpak.Builder flatpak; install with:
#   flatpak install flathub org.flatpak.Builder)
FLATPAK_BUILDER = flatpak run org.flatpak.Builder

flatpak-build:
	$(FLATPAK_BUILDER) --force-clean --user build-dir flatpak/com.doubao.Murmur.yml

# Build and install locally for the current user
flatpak-install:
	$(FLATPAK_BUILDER) --force-clean --user --install build-dir flatpak/com.doubao.Murmur.yml

# Download the local recognition, voice activity and punctuation models (~950 MB). For
# Flatpak, pass MODELS_DIR=$HOME/.var/app/com.doubao.Murmur/data/doubao-murmur/models
LOCAL_MODEL = sherpa-onnx-qwen3-asr-0.6B-int8-2026-03-25
MODELS_URL = https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models
PUNCTUATION_MODEL = sherpa-onnx-punct-ct-transformer-zh-en-vocab272727-2024-04-12-int8
PUNCTUATION_URL = https://github.com/k2-fsa/sherpa-onnx/releases/download/punctuation-models
MODELS_DIR ?= $(or $(XDG_DATA_HOME),$(HOME)/.local/share)/doubao-murmur/models

local-model:
	mkdir -p "$(MODELS_DIR)"
	curl -fL -o "$(MODELS_DIR)/silero_vad.onnx" $(MODELS_URL)/silero_vad.onnx
	curl -fL $(MODELS_URL)/$(LOCAL_MODEL).tar.bz2 | tar xj -C "$(MODELS_DIR)"
	curl -fL $(PUNCTUATION_URL)/$(PUNCTUATION_MODEL).tar.bz2 | tar xj -C "$(MODELS_DIR)"

# Download the streaming recognition and punctuation models (~550 MB); the
# unused fp32 copies are removed afterwards, leaving ~270 MB.
STREAMING_MODEL = sherpa-onnx-streaming-zipformer-bilingual-zh-en-2023-02-20

streaming-model:
	mkdir -p "$(MODELS_DIR)"
	curl -fL $(MODELS_URL)/$(STREAMING_MODEL).tar.bz2 | tar xj -C "$(MODELS_DIR)"
	cd "$(MODELS_DIR)/$(STREAMING_MODEL)" && rm -rf test_wavs \
		encoder-epoch-99-avg-1.onnx joiner-epoch-99-avg-1.onnx decoder-epoch-99-avg-1.int8.onnx
	curl -fL $(PUNCTUATION_URL)/$(PUNCTUATION_MODEL).tar.bz2 | tar xj -C "$(MODELS_DIR)"

# GPU recognition (NVIDIA): Python 3.12 with qwen-asr[vllm] (~11 GB, needs uv)
# and Qwen3-ASR 1.7B (~4.4 GB, in the Hugging Face cache). The .deb's user
# service (systemctl --user start doubao-murmur-gpu) runs the server from here.
GPU_ENV ?= $(HOME)/.local/share/doubao-murmur/gpu-env
GPU_MODEL = Qwen/Qwen3-ASR-1.7B

gpu-env:
	uv venv --python 3.12 "$(GPU_ENV)"
	uv pip install --python "$(GPU_ENV)/bin/python" 'qwen-asr[vllm]==0.0.6'
	"$(GPU_ENV)/bin/hf" download $(GPU_MODEL)

# Run the GPU server from this checkout instead of the installed package
gpu-server:
	PYTHONPATH=src "$(GPU_ENV)/bin/python" -m doubao_murmur.gpu_server

# Clean build artifacts
clean:
	rm -rf build-dir repo .flatpak-builder
	rm -rf src/*.egg-info
	find . -type d -name __pycache__ -exec rm -rf {} + 2>/dev/null || true
