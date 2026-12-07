# -*- mode: python ; coding: utf-8 -*-
"""PixivDesk macOS arm64 打包配置（PyInstaller，onedir + BUNDLE）。

构建入口：packaging/build_app.sh（或直接 pyinstaller pixivdesk.spec）。
第三方下载引擎 pixiv-novel-epub 无明确开源许可证，绝不打包进 App；
运行时通过设置界面配置的绝对路径以外部子进程调用。
"""

block_cipher = None

a = Analysis(
    ['pixivdesk/__main__.py'],
    pathex=['.'],
    binaries=[],
    datas=[],
    hiddenimports=[],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[
        # GUI 仅用 QtCore/QtGui/QtWidgets，排除未使用的重型 Qt 模块。
        'PySide6.QtWebEngineCore',
        'PySide6.QtWebEngineWidgets',
        'PySide6.QtWebEngineQuick',
        'PySide6.QtPdf',
        'PySide6.QtPdfWidgets',
        'PySide6.QtQuick',
        'PySide6.QtQuick3D',
        'PySide6.QtQml',
        'PySide6.Qt3DCore',
        'PySide6.Qt3DRender',
        'PySide6.QtCharts',
        'PySide6.QtDataVisualization',
        'tkinter',
    ],
    noarchive=False,
)
pyz = PYZ(a.pure, a.zipped_data, cipher=block_cipher)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name='PixivDesk',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,  # GUI 应用：不出现终端窗口
    target_arch='arm64',
    codesign_identity='-',  # ad-hoc 签名（未使用 Apple Developer ID，未公证）
    entitlements_file=None,
)
coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name='PixivDesk',
)
app = BUNDLE(
    coll,
    name='PixivDesk.app',
    icon='assets/pixivdesk.icns',
    bundle_identifier='com.tiramisu.pixivdesk',
    version='1.0.0',
    info_plist={
        'CFBundleDisplayName': 'PixivDesk',
        'CFBundleName': 'PixivDesk',
        'CFBundleShortVersionString': '1.0.0',
        'CFBundleVersion': '1.0.0',
        'CFBundleDevelopmentRegion': 'zh_CN',
        'CFBundleIconFile': 'pixivdesk.icns',
        'NSHighResolutionCapable': True,
        # 跟随系统浅色 / 深色模式。
        'NSRequiresAquaSystemAppearance': False,
        # 发布最低系统要求 = 整包二进制 LC_BUILD_VERSION 下限（shiboken6 6.12
        # 为 26.0）；更低版本需降级 PySide6 并重新验证。
        'LSMinimumSystemVersion': '26.0',
        'LSApplicationCategoryType': 'public.app-category.utilities',
        'NSHumanReadableCopyright': 'Copyright © 2026 tiramisu-sama. MIT License.',
        'NSSupportsAutomaticGraphicsSwitching': True,
    },
)
