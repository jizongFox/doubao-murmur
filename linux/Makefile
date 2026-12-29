.PHONY: install run test clean deb flatpak-build flatpak-install local-model streaming-model refine-model gpu-env gpu-server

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

# Download the text cleanup model, "S1-mini" by "Superwhisper" tuned for Chinese
# (1.5 GB), and convert it for llama.cpp (0.8 GB). Needs uv, which fetches a
# temporary Python with PyTorch for the conversion.
REFINE_MODEL_URL = https://huggingface.co/WIlfLin/S1-mini-Chinese/resolve/7e5ed8536e9e98fa025b895b87c42cb7e0eca023
REFINE_MODEL_FILES = LICENSE NOTICE config.json generation_config.json tokenizer.json \
	tokenizer_config.json chat_template.jinja model.safetensors
LLAMA_CPP_URL = https://github.com/ggml-org/llama.cpp/archive/refs/tags/b8681.tar.gz

refine-model:
	mkdir -p "$(MODELS_DIR)"
	set -e; work=$$(mktemp -d); trap 'rm -rf "$$work"' EXIT; mkdir "$$work/llama" "$$work/S1-mini-Chinese"; \
	curl -fL $(LLAMA_CPP_URL) | tar xz --strip-components=1 -C "$$work/llama"; \
	for file in $(REFINE_MODEL_FILES); do \
		curl -fL -o "$$work/S1-mini-Chinese/$$file" $(REFINE_MODEL_URL)/$$file; \
	done; \
	UV_TORCH_BACKEND=cpu uv run --no-project --python 3.12 --with torch --with 'transformers>=5' \
		--with numpy --with sentencepiece --with "$$work/llama/gguf-py" \
		python "$$work/llama/convert_hf_to_gguf.py" "$$work/S1-mini-Chinese" \
		--outtype q8_0 --outfile "$$work/model.gguf"; \
	cp "$$work/S1-mini-Chinese/LICENSE" "$(MODELS_DIR)/s1-mini-chinese-LICENSE"; \
	cp "$$work/S1-mini-Chinese/NOTICE" "$(MODELS_DIR)/s1-mini-chinese-NOTICE"; \
	mv "$$work/model.gguf" "$(MODELS_DIR)/s1-mini-chinese-q8_0.gguf"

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
