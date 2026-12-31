#!/bin/bash
# Install (on first run or version change) and launch ComfyUI on the shared ai-applications volume.
# The ai-base image has no python, so uv bootstraps a standalone interpreter and venv on the
# volume. Bump COMFY_VERSION and regenerate the lock with comfy-lock.sh to upgrade.
# Pinned custom nodes are listed below.
# Manager stays off: the start command does not pass --enable-manager, and
# COMFY_EXTRA_ARGS cannot turn it back on. Unpinned entries in custom_nodes are
# moved to custom_nodes.disabled.
# Models live in MODELS_DIR (shared with the other AI apps), registered via extra_model_paths.yaml.
# Input and output images live in DATA_DIR, outside the checkout.
set -euo pipefail

APP_DIR="${APP_DIR:-/srv/ai/comfy}"
COMFY_VERSION="${COMFY_VERSION:-v0.38.0}"
COMFY_REPO="${COMFY_REPO:-https://github.com/comfyanonymous/ComfyUI.git}"
PYTHON_VERSION="${PYTHON_VERSION:-3.13}"
# cu130 needs driver >= 580 and is what upstream requires for RTX 20 series and newer
TORCH_BACKEND="${TORCH_BACKEND:-cu130}"
# not COMFY_PORT: kubernetes sets that to tcp://<ip>:8188 for the comfy service
LISTEN_PORT="${LISTEN_PORT:-8188}"
MODELS_DIR="${MODELS_DIR:-/srv/models}"
DATA_DIR="${DATA_DIR:-/srv/data/comfyui}"
# extra ComfyUI flags, space separated, e.g. "--lowvram --reserve-vram 2 --disable-dynamic-vram"
COMFY_EXTRA_ARGS="${COMFY_EXTRA_ARGS:-}"

SRC_DIR="$APP_DIR/ComfyUI"
VENV_DIR="$APP_DIR/venv-py$PYTHON_VERSION"
MODEL_PATHS="$APP_DIR/extra_model_paths.yaml"
QUARANTINE_DIR="$APP_DIR/custom_nodes.disabled"
# shared model folders, named the way ComfyUI names them
MODEL_TYPES=(checkpoints vae loras embeddings controlnet upscale_models clip_vision text_encoders
  diffusion_models hypernetworks)

export UV_INSTALL_DIR="$APP_DIR/bin"
export UV_PYTHON_INSTALL_DIR="$APP_DIR/python"
export UV_CACHE_DIR="$APP_DIR/.cache/uv"
# cache and venv live on cephfs; don't rely on hardlinks
export UV_LINK_MODE=copy
export PATH="$UV_INSTALL_DIR:$PATH"

mkdir -p "$APP_DIR"
cd "$APP_DIR"

if ! command -v uv >/dev/null; then
  echo "Installing uv into $UV_INSTALL_DIR"
  curl -fsSL --retry 3 https://astral.sh/uv/install.sh | env UV_NO_MODIFY_PATH=1 sh
fi

# Clone on first run, otherwise move the existing checkout to the pinned tag
if [ ! -d "$SRC_DIR/.git" ]; then
  echo "Cloning ComfyUI $COMFY_VERSION into $SRC_DIR"
  git clone --branch "$COMFY_VERSION" "$COMFY_REPO" "$SRC_DIR"
elif [ "$(git -C "$SRC_DIR" describe --tags --exact-match 2>/dev/null || true)" != "$COMFY_VERSION" ]; then
  echo "Updating ComfyUI checkout to $COMFY_VERSION"
  git -C "$SRC_DIR" fetch --tags --force origin
  git -C "$SRC_DIR" checkout --force "$COMFY_VERSION"
fi

if [ ! -x "$VENV_DIR/bin/python" ]; then
  uv venv --python "$PYTHON_VERSION" "$VENV_DIR"
fi

# Manager is a pip package in this ComfyUI version. Remove it if a previous
# start installed it. Without --enable-manager, ComfyUI does not load it.
if "$VENV_DIR/bin/python" -c 'import importlib.util, sys; sys.exit(0 if importlib.util.find_spec("comfyui_manager") else 1)'; then
  VIRTUAL_ENV="$VENV_DIR" uv pip uninstall comfyui-manager
fi

# name|repo|sha. Add a node only by pinning it here in a PR and regenerating the lock.
# comfyui-loadimagewithsubfolder stays out: image_loader.py joins subfolder and
# image with no containment check, and upstream has no later fix.
# ComfyUI-Crystools stays out: nodes/parameters.py opens an arbitrary JSON path.
NODES=(
  "ComfyUI-LTXVideo|https://github.com/Lightricks/ComfyUI-LTXVideo.git|ced6bad92b82f90028e1e1fd5a37527302550fc5"
  "ComfyUI-QwenTTS|https://github.com/1038lab/ComfyUI-QwenTTS.git|d8122a8ba835b65fd65c113d2b273b1ad1579293"
  "ComfyUI-kaola-IndexTTS2|https://github.com/kana112233/ComfyUI-kaola-IndexTTS2.git|b618a5e39b58499bc6d4efa80c4992934bf4f84d"
  "ComfyUI_essentials|https://github.com/cubiq/ComfyUI_essentials.git|9d9f4bedfc9f0321c19faf71855e228c93bd0dc9"
  "comfyui_controlnet_aux|https://github.com/Fannovel16/comfyui_controlnet_aux.git|c2655d2970d810d8a3d71deed204cdf416b66132"
  "rgthree-comfy|https://github.com/rgthree/rgthree-comfy.git|274be266c91a00b99123230ba6b7cba210e48fd5"
  "ComfyUI-KJNodes|https://github.com/kijai/ComfyUI-KJNodes.git|01cec8f4519e35fdbd4f3e40c8e72bcf3fe692db"
  "ComfyUI-VideoHelperSuite|https://github.com/Kosinkadink/ComfyUI-VideoHelperSuite.git|079c7abc852394afeec2f516696b13372e23fb35"
  "comfyui-bbox-autorescale|https://github.com/jambread-git/ComfyUI-BBox-AutoRescale.git|ce869d72f9e8994ee80524ed3b87a8c7b50f4373"
  "deno-custom-nodes|https://github.com/Deno2026/comfyui-deno-custom-nodes.git|0baa7ab7949020bc92cb664cf42f89d19850ce9a"
)

assert_quarantine_dir() {
  local custom_real quarantine_real
  if [ -L "$QUARANTINE_DIR" ]; then
    echo "quarantine dir $QUARANTINE_DIR is a symlink" >&2
    exit 1
  fi
  custom_real=$(realpath "$SRC_DIR/custom_nodes")
  quarantine_real=$(realpath -m "$QUARANTINE_DIR")
  case "$quarantine_real" in
    "$custom_real"|"$custom_real"/*)
      echo "quarantine dir $QUARANTINE_DIR resolves under $SRC_DIR/custom_nodes" >&2
      exit 1
      ;;
  esac
}

quarantine_entry() {
  local src=$1
  local base stamp dest
  base=$(basename "$src")
  stamp=$(date -u +%Y%m%dT%H%M%SZ)
  assert_quarantine_dir
  mkdir -p "$QUARANTINE_DIR"
  dest="$QUARANTINE_DIR/${base}-${stamp}"
  if [ -e "$dest" ]; then
    dest="${dest}-$$"
  fi
  mv "$src" "$dest"
  echo "Quarantined $base to $dest"
}

is_manager_name() {
  local normalized
  normalized=$(printf '%s' "$1" | tr '[:upper:]' '[:lower:]' | tr -cd 'a-z0-9')
  case "$normalized" in
    *manager*) return 0 ;;
  esac
  return 1
}

is_pinned_name() {
  local want=$1 node name
  for node in "${NODES[@]}"; do
    IFS='|' read -r name _ _ <<< "$node"
    if [ "$name" = "$want" ]; then
      return 0
    fi
  done
  return 1
}

# Files and directories tracked by the ComfyUI checkout stay, including
# websocket_image_save.py and example_node.py.example.
is_core_custom_node() {
  local base=$1
  [ -n "$(git -C "$SRC_DIR" ls-files -- "custom_nodes/$base")" ]
}

install_node() {
  local name=$1 url=$2 sha=$3
  local dir="$SRC_DIR/custom_nodes/$name"
  local head dirty

  # A Manager install of a now-pinned node has no git metadata. Keep the old
  # tree in quarantine, then clone the pin.
  if [ -e "$dir" ] && [ ! -d "$dir/.git" ]; then
    quarantine_entry "$dir"
  fi
  if [ ! -d "$dir/.git" ]; then
    git clone "$url" "$dir"
  fi
  head=$(git -C "$dir" rev-parse HEAD)
  if [ "$head" != "$sha" ]; then
    git -C "$dir" fetch --quiet origin "$sha"
    git -C "$dir" checkout --quiet --detach "$sha"
    head=$(git -C "$dir" rev-parse HEAD)
  fi
  if [ "$head" != "$sha" ]; then
    echo "custom node $name is at $head, expected $sha" >&2
    exit 1
  fi
  git -C "$dir" reset --hard "$sha"
  git -C "$dir" clean -fdx -e .pinned-sha
  # Old pin markers are untracked; anything else means the tree drifted.
  dirty=$(git -C "$dir" status --porcelain | grep -v '^?? \.pinned-sha$' || true)
  if [ -n "$dirty" ]; then
    echo "custom node $name is not clean after reset to $sha" >&2
    printf '%s\n' "$dirty" >&2
    exit 1
  fi
}

quarantine_unpinned_nodes() {
  local entry base
  mkdir -p "$SRC_DIR/custom_nodes"
  shopt -s nullglob dotglob
  for entry in "$SRC_DIR/custom_nodes"/*; do
    base=$(basename "$entry")
    # Bytecode cache is not a node. Leave it so a restart does not move it.
    if [ "$base" = "__pycache__" ]; then
      continue
    fi
    if is_manager_name "$base"; then
      quarantine_entry "$entry"
      continue
    fi
    if is_pinned_name "$base" || is_core_custom_node "$base"; then
      continue
    fi
    quarantine_entry "$entry"
  done
  shopt -u nullglob dotglob
}

mkdir -p "$SRC_DIR/custom_nodes"
assert_quarantine_dir
for node in "${NODES[@]}"; do
  IFS='|' read -r name url sha <<< "$node"
  install_node "$name" "$url" "$sha"
done
# Restore core files such as websocket_image_save.py, then require the tracked
# tree to be clean. Pinned nodes, __pycache__, and entries about to be
# quarantined are untracked by ComfyUI, so the check ignores untracked paths.
git -C "$SRC_DIR" checkout -- custom_nodes
dirty=$(git -C "$SRC_DIR" status --porcelain --untracked-files=no -- custom_nodes)
if [ -n "$dirty" ]; then
  echo "ComfyUI custom_nodes tracked files are not clean" >&2
  printf '%s\n' "$dirty" >&2
  exit 1
fi
quarantine_unpinned_nodes

LOCK_FILE="$(dirname "${BASH_SOURCE[0]}")/comfy-requirements.lock"
if [ ! -r "$LOCK_FILE" ]; then
  echo "missing dependency lock: $LOCK_FILE" >&2
  exit 1
fi
lock_sources=$(grep '^# source: ' "$LOCK_FILE" || true)
expected_sources=$(
  echo "# source: ComfyUI|$COMFY_REPO|$COMFY_VERSION"
  for node in "${NODES[@]}"; do
    echo "# source: $node"
  done
)
if [ "$lock_sources" != "$expected_sources" ]; then
  echo "ComfyUI dependency lock does not match the pinned versions; run comfy-lock.sh" >&2
  exit 1
fi

# Reinstall from the lock on every start. The venv is on /srv, which other
# uid-1000 apps can write, so a stamp there cannot prove the packages are intact.
# Keep undeclared packages because some optional imports, such as sox in
# QwenTTS, still need them.
BUILD_CONSTRAINTS="$(dirname "$LOCK_FILE")/comfy-build-constraints.lock"
if [ ! -r "$BUILD_CONSTRAINTS" ]; then
  echo "missing build constraints: $BUILD_CONSTRAINTS" >&2
  exit 1
fi
echo "Installing locked ComfyUI dependencies"
if ! uv pip install --reinstall --python "$VENV_DIR/bin/python" --require-hashes \
    --torch-backend "$TORCH_BACKEND" --build-constraints "$BUILD_CONSTRAINTS" \
    -r "$LOCK_FILE"; then
  echo "Installing locked ComfyUI dependencies failed" >&2
  exit 1
fi

"$VENV_DIR/bin/python" -c 'import torch; print("torch", torch.__version__, "cuda:", torch.cuda.is_available())'

# Register the shared models dir; is_default makes ComfyUI-Manager download into it too
{
  echo "# generated by comfy.sh on every start; edit the script, not this file"
  echo "shared:"
  echo "  base_path: $MODELS_DIR"
  echo "  is_default: true"
  for t in "${MODEL_TYPES[@]}"; do
    mkdir -p "$MODELS_DIR/$t"
    echo "  $t: $t"
  done
} > "$MODEL_PATHS"

# Move models downloaded into the checkout over to the shared dir (clip and unet are ComfyUI's
# legacy names for text_encoders and diffusion_models). -n never overwrites a shared file (and
# exits non-zero when it skips one, hence the || true), so a name clash is left in place; the
# put_*_here placeholders are tracked by git and stay.
for t in "${MODEL_TYPES[@]}" clip:text_encoders unet:diffusion_models; do
  src="$SRC_DIR/models/${t%%:*}"
  [ -d "$src" ] || continue
  find "$src" -mindepth 1 -maxdepth 1 ! -name 'put_*_here' -exec mv -n -t "$MODELS_DIR/${t##*:}" {} + || true
done

# Same for input/output images left in the checkout from before DATA_DIR existed; the
# placeholder files tracked by git stay
for d in input output; do
  mkdir -p "$DATA_DIR/$d"
  [ -d "$SRC_DIR/$d" ] || continue
  find "$SRC_DIR/$d" -mindepth 1 -maxdepth 1 ! -name '*_here' ! -name example.png \
    -exec mv -n -t "$DATA_DIR/$d" {} + || true
done

read -r -a extra_args <<< "$COMFY_EXTRA_ARGS"
for arg in "${extra_args[@]+"${extra_args[@]}"}"; do
  case "$arg" in
    --enable-manager*)
      echo "COMFY_EXTRA_ARGS must not include $arg; Manager stays disabled" >&2
      exit 1
      ;;
  esac
done
[ ${#extra_args[@]} -eq 0 ] || echo "Extra ComfyUI args: ${extra_args[*]}"

cd "$SRC_DIR"
# bind both families: the comfy service is dual-stack and asyncio makes a "::" socket IPv6-only
exec "$VENV_DIR/bin/python" main.py --listen 0.0.0.0,:: --port "$LISTEN_PORT" \
  --extra-model-paths-config "$MODEL_PATHS" \
  --input-directory "$DATA_DIR/input" --output-directory "$DATA_DIR/output" \
  ${extra_args[@]+"${extra_args[@]}"}
