#!/usr/bin/env bash
set -e
if [[ "$OSTYPE" == "darwin"* ]] && [[ -z "$ZSH_VERSION" ]] && command -v zsh >/dev/null 2>&1; then
    echo "Detected macOS, switching to zsh..."
    exec zsh "$0" "$@"
fi

shopt -s globstar 2>/dev/null || true
cd "$(dirname "$0")/.."

glob=(./proto/osprey/**/*.proto)
out_dir="${OSPREY_PROTO_OUT:-osprey_rpc/src}"
uv run -m grpc_tools.protoc --proto_path=proto --python_out="$out_dir" --pyi_out="$out_dir" --grpc_python_out="$out_dir" "${glob[@]}"
