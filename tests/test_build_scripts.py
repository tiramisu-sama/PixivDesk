"""构建脚本静态检查：bash 语法 + helper 签名顺序。

不执行构建，只验证脚本语法与「helper 先单独签名、整包 --deep 在后」的硬顺序。
"""

import pathlib
import subprocess

ROOT = pathlib.Path(__file__).resolve().parents[1]


def test_build_scripts_bash_syntax():
    for name in ("build_app.sh", "build_login_helper.sh", "test_login_helper.sh"):
        path = ROOT / "packaging" / name
        proc = subprocess.run(["bash", "-n", str(path)], capture_output=True, text=True)
        assert proc.returncode == 0, proc.stderr


def test_helper_built_before_pyinstaller_and_signed_before_bundle():
    text = (ROOT / "packaging" / "build_app.sh").read_text(encoding="utf-8")
    lines = text.splitlines()

    def find(predicate):
        return next(i for i, line in enumerate(lines) if predicate(line))

    code = [line for line in lines if not line.strip().startswith("#")]
    helper_build = find(lambda l: "build_login_helper.sh" in l and not l.strip().startswith("#"))
    pyinstaller = find(lambda l: "PyInstaller" in l and not l.strip().startswith("#"))
    helper_sign = find(lambda l: "codesign" in l and "--force" in l and "HELPER_DST" in l)
    bundle_sign = find(lambda l: "codesign --force --deep" in l)
    helper_reverify = len(lines) - 1 - next(
        i for i, line in enumerate(reversed(lines))
        if "codesign --verify --strict" in line and "HELPER_DST" in line
    )
    assert helper_build < pyinstaller, "helper 构建必须在 PyInstaller 之前（早失败）"
    assert helper_sign < bundle_sign, "helper 单独签名必须在整包 --deep 之前"
    assert bundle_sign < helper_reverify, "整包签名后必须再验一次 helper"
    assert code  # 脚本非空
