#!/bin/bash
# PixivDesk macOS arm64 可复现构建脚本（默认 ad-hoc 签名，不做公证）。
#
# 用法：
#   bash packaging/build_app.sh
# 可选环境变量：
#   PIXIVDESK_BUILD_PYTHON     指定构建用 Python（默认仓库内 .venv/bin/python）
#   PIXIVDESK_CODESIGN_IDENTITY
#       指定代码签名身份（默认 "-"，即 ad-hoc）。使用固定的自签名证书可以让
#       钥匙串条目的归属与「始终允许」在重新打包后仍然有效：
#         1. 打开「钥匙串访问 → 证书助理 → 创建证书…」；
#         2. 名称任取，证书类型选「代码签名」，自签名；
#         3. 打包前设置：export PIXIVDESK_CODESIGN_IDENTITY='<证书名>'
#       不设置时行为与原来完全一致（ad-hoc 重签）。
#
# 产物：dist/PixivDesk.app（构建产物不提交 Git）。
# 第三方下载引擎不打包进 App，保持独立安装、运行时绝对路径外部调用。
set -euo pipefail
cd "$(dirname "$0")/.."

PYTHON="${PIXIVDESK_BUILD_PYTHON:-.venv/bin/python}"
# 默认仍为 ad-hoc（"-"），不改变现有打包行为。
SIGN_IDENTITY="${PIXIVDESK_CODESIGN_IDENTITY:--}"

if [[ ! -x "$PYTHON" ]]; then
    echo "错误：找不到构建 Python：$PYTHON" >&2
    echo "请先按锁定清单创建 venv 并安装依赖：python3.13 -m venv .venv && .venv/bin/pip install -r packaging/build-constraints.txt" >&2
    exit 1
fi

# 构建前依赖版本预检：按冻结清单逐项校验 Python 与依赖版本，
# 缺失或不一致即明确报错并退出，不自动安装 / 降级 / 调整环境。
# 校验依据即现有锁定清单 packaging/build-constraints.txt，不重复维护版本信息。
# Python 解释器固定 3.13.13（arm64）。
"$PYTHON" - <<'PYCHECK'
import sys
from importlib import metadata

EXPECTED_PYTHON = "3.13.13"
errors = []

actual_python = sys.version.split()[0]
if actual_python != EXPECTED_PYTHON:
    errors.append(f"Python 版本不符：期望 {EXPECTED_PYTHON}，实际 {actual_python}")

constraints = {}
with open("packaging/build-constraints.txt", encoding="utf-8") as fh:
    for line in fh:
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        name, _, version = line.partition("==")
        constraints[name.strip()] = version.strip()

for name, want in sorted(constraints.items()):
    try:
        got = metadata.version(name)
    except metadata.PackageNotFoundError:
        errors.append(f"依赖缺失：{name}（期望 {want}）")
        continue
    if got != want:
        errors.append(f"依赖版本不符：{name} 期望 {want}，实际 {got}")

if errors:
    print("错误：构建依赖预检未通过，已停止构建（不自动安装/调整环境）：", file=sys.stderr)
    for err in errors:
        print(f"  - {err}", file=sys.stderr)
    print("请按锁定清单准备环境后重试：", file=sys.stderr)
    print("  python3.13 -m venv .venv && .venv/bin/pip install -r packaging/build-constraints.txt", file=sys.stderr)
    sys.exit(1)

print(f"构建依赖预检通过：Python {actual_python}，{len(constraints)} 项依赖版本与锁定清单一致。")
PYCHECK

# 构建无痕登录 helper：放在 PyInstaller 之前，编译 / 门禁失败
# 早退出，省掉漫长的打包。产物 build/login-helper/pixivdesk-login-helper。
bash packaging/build_login_helper.sh

# 生成应用图标（矢量绘制，可复现）。
"$PYTHON" packaging/make_icon.py

# 打包（onedir + BUNDLE，arm64，无控制台）。
"$PYTHON" -m PyInstaller --noconfirm --clean pixivdesk.spec

# 放置登录 helper 并单独签名。必须在整包签名之前：
# 先签整包再塞 helper 会破坏外层封印，--verify --deep --strict 必然失败。
HELPER_SRC=build/login-helper/pixivdesk-login-helper
HELPER_DST=dist/PixivDesk.app/Contents/Helpers/pixivdesk-login-helper
mkdir -p "$(dirname "$HELPER_DST")"
install -m 0755 "$HELPER_SRC" "$HELPER_DST"
codesign --force --sign "$SIGN_IDENTITY" --identifier com.tiramisu.pixivdesk.login-helper "$HELPER_DST"
codesign --verify --strict --verbose=2 "$HELPER_DST"

# 整包重签并校验（Apple Silicon 要求所有可执行文件至少 ad-hoc 签名）。
codesign --force --deep --sign "$SIGN_IDENTITY" dist/PixivDesk.app
codesign --verify --deep --strict dist/PixivDesk.app

# 整包 --deep 重签后再验一次 helper，确认其签名仍然有效。
codesign --verify --strict --verbose=2 "$HELPER_DST"
# ad-hoc 输出 `Signature=adhoc`，证书签名输出 `Signature size=...`：只匹配前缀，
# 两种身份都能通过（set -e 下 grep 无匹配会直接中断打包）。
codesign -dv "$HELPER_DST" 2>&1 | grep -E '^(Identifier|Signature)'

echo ""
echo "构建完成：dist/PixivDesk.app"
if [[ "$SIGN_IDENTITY" == "-" ]]; then
    echo "签名状态：ad-hoc（未经 Apple 公证，首次打开见 README 的 Gatekeeper 说明）"
else
    echo "签名状态：$SIGN_IDENTITY（自签名证书；未经 Apple 公证，首次打开见 README 的 Gatekeeper 说明）"
fi
