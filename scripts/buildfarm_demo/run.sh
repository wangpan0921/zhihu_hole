#!/usr/bin/env bash
# 在独立工作区中运行，不修改受版本管理的 message.txt。
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")"
demo_root="$PWD"
BAZEL="${BAZEL:-bazel}"
if [[ "$BAZEL" == */* ]]; then BAZEL="$(realpath "$BAZEL")"; fi
"$BAZEL" --version
mkdir -p .state
run_root="$(mktemp -d "$demo_root/.state/run-XXXXXX")"
mkdir "$run_root/workspace"
cp .bazelversion WORKSPACE BUILD.bazel message.txt "$run_root/workspace/"
cd "$run_root/workspace"

endpoint="${BUILDFARM_ENDPOINT:-grpc://127.0.0.1:18980}"
common=(
  --enable_bzlmod=false
  --disk_cache=
  --action_env=PATH=/usr/bin:/bin
  --remote_instance_name=shard
  --remote_timeout=60
  --remote_download_outputs=all
  --color=no --curses=no
)
build() {
  local label="$1" mode="$2" expected="$3" result="$4"
  local base="$run_root/$label"
  local flags=()
  if [[ "$mode" == cache ]]; then
    flags=("--remote_cache=$endpoint" --spawn_strategy=standalone --remote_upload_local_results=true)
  else
    flags=("--remote_executor=$endpoint" --spawn_strategy=remote --remote_local_fallback=false)
  fi
  printf '\n===== %s =====\n' "$label"
  timeout 180 "$BAZEL" --batch --ignore_all_rc_files --output_base="$base" build \
    "${common[@]}" "${flags[@]}" \
    --build_event_json_file="$run_root/$label.bep.json" \
    --execution_log_json_file="$run_root/$label.exec.json" \
    //:hello 2>&1 | tee "$run_root/$label.log"
  # 仅检查目标 action；internal 等 Bazel 内部进程不影响判断。
  case "$expected" in
    hit) grep -Eq '[1-9][0-9]* remote cache hit' "$run_root/$label.log" ;;
    remote) grep -Eq '[1-9][0-9]* remote([,. ]|$)' "$run_root/$label.log"
            ! grep -Eq '[1-9][0-9]* remote cache hit' "$run_root/$label.log" ;;
    local) grep -Eq '[1-9][0-9]* local([,. ]|$)' "$run_root/$label.log"
           ! grep -Eq '[1-9][0-9]* remote cache hit' "$run_root/$label.log" ;;
  esac
  test "$(cat bazel-bin/hello.txt)" = "$result"
}

# 为每次实验生成不同 action key；不清空或污染已有服务的业务缓存。
nonce="$(basename "$run_root")"
printf 'hello buildfarm %s\n' "$nonce" > message.txt
expected="$(LC_ALL=C tr '[:lower:]' '[:upper:]' < message.txt)"
build 01-local-upload cache local "$expected"
build 02-other-client-hit cache hit "$expected"

printf 'hello remote execution %s\n' "$nonce" > message.txt
expected="$(LC_ALL=C tr '[:lower:]' '[:upper:]' < message.txt)"
build 03-remote-execute remote remote "$expected"
build 04-other-client-hit remote hit "$expected"

printf 'changed input %s\n' "$nonce" > message.txt
expected="$(LC_ALL=C tr '[:lower:]' '[:upper:]' < message.txt)"
build 05-input-change remote remote "$expected"
build 06-changed-input-hit remote hit "$expected"
printf '\n六组验证通过，日志目录：%s\n' "$run_root"
