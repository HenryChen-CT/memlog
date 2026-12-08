#!/bin/zsh
# 编译 sensors/*.swift 到 bin/，并用固定证书签名，避免每次编译后重新授权
# 用法：build.sh                  编译全部
#       build.sh image_ocr        只编译指定的（不动其他已授权的二进制）
set -euo pipefail
cd "$(dirname "$0")/.."
IDENTITY="${MEMLOG_SIGN_IDENTITY:-memlog-dev}"
# 没有这张自签名证书就用 ad-hoc 签名：能用，只是每次重新编译后钥匙串会再问一次「始终允许」
if ! security find-identity -v -p codesigning 2>/dev/null | grep -q "\"$IDENTITY\""; then IDENTITY="-"; fi
mkdir -p bin
tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT
sources=(sensors/*.swift)
if (( $# )); then sources=(); for b in "$@"; do sources+=("sensors/$b.swift"); done; fi
for src in "${sources[@]}"; do
  base="$(basename "$src" .swift)"
  [[ "$base" == "common" ]] && continue
  name="memlog-$(echo "$base" | tr '_' '-')"
  # 多文件编译时只有 main.swift 可以写顶层代码，所以把入口文件复制成 main.swift
  cp "$src" "$tmp/main.swift"
  files=("$tmp/main.swift")
  if [[ "$base" != "keychain" && "$base" != "image_ocr" && -f sensors/common.swift ]]; then files=("sensors/common.swift" "${files[@]}"); fi
  # 先在临时目录里编译、签名，再整个换过去：直接覆盖正在运行的程序文件，系统还按旧文件缓存着签名，
  # 新进程一启动就被结束（launchd 报 OS_REASON_CODESIGNING，2026-11-27 重编菜单栏时遇到）。
  # 换过去之后头几次启动仍可能被结束（2026-12-01 又遇到，第 7 次才起来），launchd 会自己重试，约半分钟
  swiftc -O "${files[@]}" -o "$tmp/$name"
  codesign --force --sign "$IDENTITY" --identifier "com.memlog.$name" "$tmp/$name"
  mv -f "$tmp/$name" "bin/$name"
  echo "built bin/$name"
done
