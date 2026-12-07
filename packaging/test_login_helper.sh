#!/bin/bash
# helper Cookie 选取纯逻辑单测：swiftc 断言式 harness，不依赖 XCTest / WKWebView。
# 与正式构建同 target（arm64-apple-macos13.0）、同 -swift-version 5，顺带验证纯逻辑文件可编译。
set -euo pipefail
cd "$(dirname "$0")/.."

command -v xcrun >/dev/null || { echo "错误：未找到 xcrun，请先安装 Xcode Command Line Tools（xcode-select --install）" >&2; exit 1; }
SDK="$(xcrun --sdk macosx --show-sdk-path)"

TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT

xcrun swiftc -O -swift-version 5 \
    -target arm64-apple-macos13.0 -sdk "$SDK" \
    -framework Foundation \
    helper/login_helper/CookieSelection.swift \
    helper/login_helper/LoginProbePolicy.swift \
    helper/login_helper/tests/main.swift \
    -o "$TMP/cookie-selection-tests"

"$TMP/cookie-selection-tests"
