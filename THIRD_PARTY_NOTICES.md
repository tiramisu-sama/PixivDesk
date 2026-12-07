# 第三方组件声明（Third-Party Notices）

PixivDesk 自身的源代码以 [MIT 许可证](LICENSE) 发布。

本仓库**不包含**任何第三方源代码，也不提供预构建的二进制文件。下面列出的第三方组件，都是在你安装依赖或自行构建时，从各自的官方渠道获取的。它们的许可证以各项目随附的许可证文本为准，本文件只作说明，不构成法律意见。

## 1. 运行时依赖

从源码运行和打包时都会用到。

| 组件 | 锁定版本 | 许可证 | 说明 |
| --- | --- | --- | --- |
| PySide6（PySide6_Essentials） | 6.12.0 | LGPL-3.0-only、GPL-2.0-only 或 GPL-3.0-only 三选一（另有商业许可） | Qt for Python 官方绑定。本项目只使用 QtCore、QtGui、QtWidgets。 |
| shiboken6 | 6.12.0 | LGPL-3.0-only、GPL-2.0-only 或 GPL-3.0-only 三选一（另有商业许可） | PySide6 的绑定运行时。 |
| Qt 6 框架 | 随 PySide6 wheel 提供 | LGPL-3.0-only、GPL-2.0-only 或 GPL-3.0-only 三选一（另有商业许可） | Qt 自身还包含一些各自授权的第三方组件，详见 Qt 文档中的「Licenses Used in Qt」。 |
| requests | 2.34.2 | Apache-2.0 | HTTP 客户端 |
| urllib3 | 2.8.0 | MIT | requests 的依赖 |
| idna | 3.20 | BSD-3-Clause | requests 的依赖 |
| charset-normalizer | 3.5.3 | MIT | requests 的依赖 |
| certifi | 2026.11.20 | MPL-2.0 | CA 根证书包。源码可在 PyPI 或其 GitHub 仓库获取。 |
| CPython 运行时 | 3.13.13 | PSF-2.0 | 打包后的 `.app` 会内嵌 Python 解释器及其标准库依赖的组件，例如 OpenSSL、libffi、zlib、SQLite 等，各自遵循自己的许可证。 |

> `packaging/build-constraints.txt` 中还锁定了 `PySide6_Addons`、`PySide6_WebEngine`、`PySide6_Pdf`，它们是 `PySide6` 元包自动带入的。`pixivdesk.spec` 已在 `excludes` 中排除 `WebEngine`、`Pdf`、`Quick`、`Qml`、`3D`、`Charts`、`DataVisualization` 等 Python 绑定模块，PixivDesk 运行时不使用它们（打包产物中不含 `QtWebEngine`、`Qt3D`、`QtCharts`、`QtDataVisualization`）；但在 `PySide6` 元包下，PyInstaller 的 `QtGui` 图像插件链（`libqpdf.dylib`）仍可能附带 `QtPdf` 及 `QtQuick`/`QtQml` 底层 Qt 框架动态库（同属 `LGPL-3.0-only OR GPL-2.0-only OR GPL-3.0-only` 许可）。

## 2. 构建与开发工具

这些工具只在构建或测试时使用，它们的代码不会进入 PixivDesk 源码。

| 组件 | 锁定版本 | 许可证 | 说明 |
| --- | --- | --- | --- |
| PyInstaller | 6.22.3 | GPL-2.0-or-later，附 Bootloader Exception | 该例外允许用它打包任意许可证的程序。打包产物中只包含其引导程序，受该例外保护。 |
| pyinstaller-hooks-contrib | 2026.10 | GPL-2.0-or-later 与 Apache-2.0 双重授权（运行时 hook 为 Apache-2.0） | |
| altgraph、macholib | 0.17.5、1.16.4 | MIT | PyInstaller 的依赖 |
| setuptools | 84.2.1 | MIT | |
| packaging | 26.4 | Apache-2.0 或 BSD-2-Clause | |
| pytest、pluggy、iniconfig | 9.2.0、1.7.0、2.3.1 | MIT | 仅用于测试 |
| Pygments | 2.21.0 | BSD-2-Clause | pytest 的依赖 |

登录窗口小程序（`helper/login_helper/`）只链接 macOS 系统框架（Cocoa、WebKit 等）。这些框架由系统提供，不随本项目分发。

## 3. 分发打包产物（`.app`）时的义务

如果你分发自己构建的 `PixivDesk.app`，其中会包含上面运行时依赖的二进制文件。分发前请至少做到：

1. **PySide6 / shiboken6 / Qt（LGPLv3）**
   - 随产物附上 LGPLv3 许可证全文（及其所引用的 GPLv3 文本），以及 Qt 和 PySide6 的版权声明。
   - 保持动态链接，让用户能替换 Qt / PySide6 库。本项目使用 PyInstaller 的 onedir 模式，Qt 框架以独立的动态库形式放在 `PixivDesk.app/Contents/Frameworks/` 下，满足这一要求。**不要**改用 onefile 模式或静态链接。
   - 说明如何获取所用版本（6.12.0）的 Qt 和 PySide6 源码，例如给出官方下载地址；或者在被索取时提供源码。
   - 不得以禁止用户修改或逆向调试这些库的条款限制最终用户。
2. **certifi（MPL-2.0）**：附上 MPL-2.0 许可证，并注明可以在哪里获取其源码。
3. **requests（Apache-2.0）**：附上 Apache-2.0 许可证，以及该项目的 NOTICE 文件（如有）。
4. **CPython 及其内嵌组件**：附上 PSF 许可证，以及 OpenSSL 等组件的许可证文本。
5. **其他 MIT / BSD 组件**：保留各自的版权与许可声明。

本项目目前**只发布源代码**，不在 GitHub Releases 上提供预构建的 `.app`。今后如果提供，上述许可证文本与源码获取说明会一并随产物发布。

## 4. 外部下载引擎：pixiv-novel-epub

- 项目地址：https://github.com/Luos3933/pixiv-novel-epub
- 截至本文撰写时，该仓库**没有**提供许可证文件。按照著作权的默认规则，这意味着除作者明确许可的范围外，保留一切权利。
- 因此，PixivDesk **不包含、不复制、不修改、不打包、不分发**它的任何代码或文件。
  - 用户需要自行从上游获取并安装它，并自行遵守上游项目的条款。
  - PixivDesk 只在运行时，以外部子进程的方式调用用户本机上已安装的副本。
- PixivDesk 与该项目及其作者没有关联。

## 5. 商标与内容

- 「pixiv」是 pixiv Inc. 的商标。PixivDesk 是非官方项目，与 pixiv Inc. 没有任何关联，也未获其认可。
- 应用图标由 `packaging/make_icon.py` 绘制（书本加下载箭头），没有使用 pixiv 的标志或任何商标图形。
- 通过 PixivDesk 下载的作品，著作权归原作者所有。请仅用于个人离线阅读，并遵守 pixiv 的服务条款。
