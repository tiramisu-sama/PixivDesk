#!/bin/bash
# 构建 PixivDesk 无痕登录 helper。产物：build/login-helper/pixivdesk-login-helper
# 门禁：仅 arm64；LC_BUILD_VERSION minos 必须是 13.0；只能链接系统库（禁止 @rpath / 内嵌 Swift 运行库）。
set -euo pipefail
cd "$(dirname "$0")/.."

SRCS=(helper/login_helper/CookieSelection.swift helper/login_helper/LoginProbePolicy.swift helper/login_helper/main.swift)
PLIST=helper/login_helper/Info.plist
OUT_DIR=build/login-helper
OUT="$OUT_DIR/pixivdesk-login-helper"

command -v xcrun >/dev/null || { echo "错误：未找到 xcrun，请先安装 Xcode Command Line Tools（xcode-select --install）" >&2; exit 1; }
SDK="$(xcrun --sdk macosx --show-sdk-path)"
echo "swiftc: $(xcrun swiftc --version 2>&1 | head -1)"
echo "SDK:    $(xcrun --sdk macosx --show-sdk-version)"

plutil -lint "$PLIST" >/dev/null
rm -rf "$OUT_DIR"; mkdir -p "$OUT_DIR"
xcrun swiftc -O -swift-version 5 \
    -target arm64-apple-macos13.0 -sdk "$SDK" \
    -framework AppKit -framework WebKit \
    -Xlinker -sectcreate -Xlinker __TEXT -Xlinker __info_plist -Xlinker "$PLIST" \
    "${SRCS[@]}" -o "$OUT"

# 门禁 1：架构
ARCHS="$(lipo -archs "$OUT")"
[[ "$ARCHS" == "arm64" ]] || { echo "错误：helper 架构应为 arm64，实际 $ARCHS" >&2; exit 1; }
# 门禁 2：minos（LC_BUILD_VERSION）
MINOS="$(otool -l "$OUT" | awk '/LC_BUILD_VERSION/{f=1} f&&$1=="minos"{print $2; exit}')"
[[ "$MINOS" == "13.0" ]] || { echo "错误：helper minos 应为 13.0，实际 '${MINOS:-无}'" >&2; exit 1; }
# 门禁 3：只链接系统库
BAD="$(otool -L "$OUT" | tail -n +2 | awk '{print $1}' | grep -vE '^/(System/Library/Frameworks|usr/lib)/' || true)"
[[ -z "$BAD" ]] || { echo "错误：helper 链接了非系统库：$BAD" >&2; exit 1; }
# 门禁 4：Info.plist 已嵌入
otool -s __TEXT __info_plist "$OUT" | grep -q . || { echo "错误：未嵌入 Info.plist" >&2; exit 1; }

echo "helper 构建完成：${OUT}（arm64，minos ${MINOS}）"
