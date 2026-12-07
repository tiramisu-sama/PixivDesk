# PixivDesk

PixivDesk 是一个 macOS 桌面客户端，用来把 Pixiv 上的小说下载到本地，保存为 UTF-8 TXT 文件，方便离线阅读和个人存档。

- 支持单篇和系列。系列会同时输出「逐章文件」和「合并后的总集」。
- 支持增量续传、正文更新检查、取消与重试，旧版本文件自动归档。
- 界面基于 PySide6；登录窗口是一个独立的原生 Swift 小程序。
- 实际的下载工作由第三方命令行工具 [`pixiv-novel-epub`](https://github.com/Luos3933/pixiv-novel-epub) 完成。它需要你自行安装，本仓库不包含、也不分发它的任何代码。

> **非官方项目。** PixivDesk 与 pixiv Inc. 没有任何关联，也未获其认可。「pixiv」是 pixiv Inc. 的商标。请遵守 Pixiv 的服务条款，并尊重作品作者的版权：下载内容仅供你个人离线阅读，不要再分发。

## 功能

- **粘贴即下载**：粘贴作品链接或 ID 即可加入队列。系列链接会自动识别为系列；纯数字默认按单篇处理。
- **系列双形态输出**：逐章文件命名为 `【001】章节名.txt`，同时生成 `【总集】作品名.txt`。章节标题保留原文，正文按原始字节写入。
- **增量续传与更新检查**：按本地已有章节与远端目录比对，只补下缺失的章节。作者修改过正文的章节会重新下载。
- **安全的文件发布**：成品原子写入；被替换的旧版本移入 `.trash`，不会被静默覆盖。
- **手动合并**：可以自行勾选、排序章节（包括 `.trash` 中的历史版本），重新生成总集。
- **任务管理**：真实进度显示，支持取消、重试、删除任务。取消或退出时会结束整个下载进程组，不留后台进程。
- **隐私优先的登录**：用独立的无痕登录窗口登录，凭证只保存在 macOS 钥匙串（详见[安全与隐私](#安全与隐私)）。
- **原生体验**：Apple Silicon 原生构建，跟随系统浅色 / 深色模式，自动识别系统代理，防止重复启动。

## 系统要求

| 项目 | 要求 |
| --- | --- |
| 硬件 | Apple Silicon（arm64）Mac。不支持 Intel Mac、Windows 和 Linux。 |
| 打包后的 `.app` | **macOS 26.0 或更高**（原因见下文） |
| 从源码运行 | Python 3.13；PySide6 能在你的系统上安装即可 |
| 下载引擎 | `pixiv-novel-epub`，需单独安装（见[安装下载引擎](#1-安装下载引擎)） |
| 构建登录窗口与 `.app` | Xcode Command Line Tools（`xcode-select --install`） |

**为什么 `.app` 要求 macOS 26.0？** 打包后的应用里，每个二进制文件都声明了自己能运行的最低系统版本（Mach-O 的 `LC_BUILD_VERSION`），应用整体的下限取其中最高的一个。用当前锁定的 PySide6 / shiboken6 6.12.0 构建时，这个最高值来自 shiboken6，是 26.0，所以 `Info.plist` 里的 `LSMinimumSystemVersion` 也设为 26.0。各组件的下限分别是：shiboken6 26.0，Qt 框架 14.4，libpython 12.1，PyInstaller 引导程序 11.0。登录窗口小程序单独构建，下限是 13.0。

如果你的系统低于 26.0，可以尝试从源码运行：pip 会按你的系统挑选可安装的 PySide6 版本。不过，项目只在「PySide6 6.12 + macOS 26 及以上」上做过验证，更旧的组合没有测试过。

## 安装

本仓库只提供源代码，不提供预构建的 `.app`。你可以直接从源码运行，也可以在本机自行构建 `.app`。

### 1. 安装下载引擎

PixivDesk 通过外部子进程调用 `pixiv-novel-epub`。推荐把它装在 PixivDesk 的默认引擎目录里，这样设置界面的「自动探测」可以直接找到：

```bash
ENGINE="$HOME/Library/Application Support/PixivDesk/engine"
git clone https://github.com/Luos3933/pixiv-novel-epub.git "$ENGINE"
git -C "$ENGINE" checkout 85fd5bba5780a1de71a6bfb12c139ca4fac8a786   # 已验证兼容的版本
python3.13 -m venv "$ENGINE/.venv"
"$ENGINE/.venv/bin/pip" install -r "$ENGINE/requirements.txt"
```

已验证兼容的版本：

| 项 | 值 |
| --- | --- |
| commit | `85fd5bba5780a1de71a6bfb12c139ca4fac8a786` |
| 包版本 | `pixiv_novel_toolkit.__version__ == "0.10.1"` |
| 运行环境 | 独立 venv，Python 3.13（arm64） |

上游仓库目前没有许可证文件。PixivDesk 因此只把它当作外部程序调用，不复制、不打包、不分发它的代码。使用前请自行了解并遵守上游项目的条款。升级到其他版本前，建议先确认兼容性。

### 2. 从源码运行

```bash
git clone https://github.com/tiramisu-sama/PixivDesk.git
cd PixivDesk
python3.13 -m venv .venv
.venv/bin/pip install -r packaging/build-constraints.txt   # 锁定版本的依赖
bash packaging/build_login_helper.sh                     # 构建登录窗口（可选）
.venv/bin/python -m pixivdesk
```

关于登录窗口：

- 从源码运行时，程序默认在 `build/login-helper/` 下寻找登录窗口小程序。也可以用环境变量 `PIXIVDESK_LOGIN_HELPER` 指定它的路径。
- 如果没有构建它，仍可以用「手动粘贴 Cookie」的方式登录。

### 3. 在本机构建 `.app`

```bash
python3.13 -m venv .venv
.venv/bin/pip install -r packaging/build-constraints.txt
bash packaging/build_app.sh          # 产物：dist/PixivDesk.app
```

`build_app.sh` 会依次做这些事：

1. 逐项核对 Python 与锁定依赖的版本。版本不符时直接报错退出，不会自动安装或改动你的环境。
2. 构建登录窗口小程序，并通过检查：仅 arm64、最低系统 13.0、只链接系统库。
3. 生成图标。
4. 用 PyInstaller 打包（onedir 模式）。
5. 对登录窗口小程序和整个应用分别做 ad-hoc 签名，最后复核签名。

如果想让钥匙串里的「始终允许」在重新打包后继续有效，可以先在「钥匙串访问」里创建一个自签名的代码签名证书，再设置 `export PIXIVDESK_CODESIGN_IDENTITY='<证书名>'` 后打包。

**安装到 `/Applications`**：把 `.app` 复制到一个**空位置**，可以用 Finder 拖拽或 `ditto dist/PixivDesk.app /Applications/PixivDesk.app`。不要直接覆盖已有的 App：覆盖可能残留旧文件、破坏框架内的符号链接，导致验签失败。安装后请对最终副本执行：

```bash
codesign --verify --deep --strict /Applications/PixivDesk.app
```

### 4. Gatekeeper 与首次打开

构建出的 App 使用 ad-hoc 签名，**没有经过 Apple 公证**。

- 在本机构建的 App 不带隔离（quarantine）属性，通常可以直接双击打开。
- 如果 App 是从别处拷来的，被 Gatekeeper 阻止时，请先确认它确实是你自己构建的，再到「系统设置 → 隐私与安全性」点击「仍要打开」。macOS 15 起不再支持「右键 → 打开」这种绕过方式。
- 受描述文件（MDM）管理的电脑可能连「仍要打开」都不提供。这时只能对**你自己构建、确认可信**的 App 执行 `xattr -dr com.apple.quarantine /path/to/PixivDesk.app`。来路不明的程序不要这样做。
- 以上都**不需要**关闭 SIP 或任何系统安全机制。`spctl -a -vv` 显示 `rejected` 是未公证应用的正常结果。

## 首次配置

所有配置都在主窗口的「设置」区完成。

1. **下载引擎路径**：打开「下载引擎 → 第三方路径…」，填写引擎 venv 中 `python` 和 `cli.py` 的绝对路径。引擎装在默认目录时，点「自动探测」即可。路径无效时，下载和清理功能会给出提示，不会误操作本地文件。
2. **登录（可选）**：不登录也可以下载公开作品。需要登录才能查看的作品，请点「登录态 → 登录 Pixiv…」，有两种方式：
   - **无痕登录窗口（推荐）**：弹出独立的「PixivDesk 登录」窗口，使用 WKWebView 的无痕存储，不保存浏览记录和密码。
     - 支持 pixiv ID / 邮箱 + 密码登录，也支持两步验证；**不支持** Google / Apple / X 等第三方账号登录。
     - 登录完成后，程序先向 Pixiv 确认登录有效，确认成功才写入钥匙串。
     - 取消或关闭窗口不会改变原来的登录状态。
   - **手动粘贴 Cookie（备用）**：粘贴浏览器里的 `PHPSESSID=…`，验证通过后才保存。输入框为密码模式，保存后自动清空。
3. **保存目录**：成品默认保存在 `~/Downloads/Pixiv`，可以在「保存目录」中修改。

切换账号时，钥匙串条目会被替换为新凭证，但**不会**在服务器端注销旧账号的会话；如有需要，请在网页端自行退出。

## 代理

登录窗口和下载请求走的是两套网络栈，代理行为不同：

- **登录窗口（WKWebView）**：只使用 **macOS 系统代理**（「系统设置 → 网络 → 代理」中的手动 HTTP/HTTPS、SOCKS 或 PAC），**不读取**终端的 `HTTP(S)_PROXY` 环境变量。
- **登录验证与下载（Python requests）**：先读环境变量中的代理；没有时，回退到系统设置里的**手动 HTTP/HTTPS 代理**。PAC 和纯 SOCKS 的系统代理对这一路不生效。

因此，如果你**只**配置了 PAC 或 SOCKS 系统代理，可能出现「登录窗口能打开，但登录验证提示网络错误」的情况。此时凭证不会被保存，原有的登录状态也不变。解决办法是在系统设置里补配一个手动 HTTP/HTTPS 代理。

## 日常使用

- 从 Finder、Dock 或启动台打开即可，不会弹出终端窗口。同一时间只能运行一个实例。
- 粘贴链接或 ID 后点「下载」。任务表显示的进度来自磁盘上已写入的章节数与远端目录总数。
- 「取消当前任务」「重试选中任务」「删除选中任务」可以管理队列。
- 「打开工作目录」查看引擎的工作区。「清理 .trash 历史…」只清理工作区 `.trash` 中已下架的旧章节；续传记录、成品目录及其 `.trash` 不受影响。
- 「手动合并…」打开一个成品目录，勾选、排序章节（可选用 `.trash` 中的历史版本）后重新生成总集。旧的总集会被复制进 `.trash`，逐章文件保持不动。
  - 之后再次下载同一作品时，会重新生成总集，手动合并的版本会被移入 `.trash`，可以从那里找回。
- 「查看技术日志…」可以查看脱敏后的下载日志，便于排查问题。
- 关闭窗口或按 Cmd+Q 即可退出。如果有任务正在下载，程序会先取消任务并清理下载进程。

## 数据位置

所有数据都存放在 App 包之外，替换或升级 App 不会丢失。

| 内容 | 位置 |
| --- | --- |
| 配置 | `~/Library/Application Support/PixivDesk/config.json`（权限 0600） |
| 下载引擎与工作区 | `~/Library/Application Support/PixivDesk/engine/`（推荐位置） |
| 引擎技术日志 | `<引擎目录>/logs/download.log` |
| 登录凭证 | macOS 钥匙串，服务名为 `PixivDesk` |
| 小说成品 | 你设置的保存目录（默认 `~/Downloads/Pixiv`） |
| 单实例锁 | `$TMPDIR/pixivdesk.lock` |

两个高级选项可在 `config.json` 中关闭（默认开启）：

- `"catalog_replay": false`：关闭系列目录的复用。
- `"skip_series_cover": false`：关闭「跳过原图封面」。

## 安全与隐私

- **凭证只存钥匙串**：Cookie 只长期保存在 macOS 钥匙串中，并经过白名单过滤，只保留 `PHPSESSID`。
  - 它不会写进配置文件或日志，也不会出现在任何进程的命令行参数里。
- **登录窗口进程隔离**：登录窗口小程序不访问钥匙串，不写任何文件，只使用无痕存储。
  - 启动参数里不含 Cookie。
  - 主程序和登录窗口各对 Cookie 做一次白名单过滤。
  - 只有在登录确认有效之后，主程序才会写入钥匙串。
- **任务期临时凭证**：下载期间，下载引擎需要从它目录里的 `pixiv_cookie.txt` 读取 Cookie。
  - PixivDesk 以独占方式新建这个文件，权限 0600，不跟随符号链接；任务结束（成功、失败或取消）后删除。
  - 如果这个位置已经有一个不是 PixivDesk 创建的文件或链接，程序会保留它、停止下载，并提示完整路径。
- **异常退出后的自动清理**：如果程序被强制结束，下次启动时会先按文件身份（inode）确认残留的临时凭证确实是自己留下的，再删除它，并结束遗留的下载进程组。无法确认归属的文件只提示，不删除。
- **日志脱敏**：技术日志中的 Cookie、令牌等敏感字段会被替换，界面上的进度文字不会拼入原始日志内容。

发现安全问题时，请通过 GitHub 的私密漏洞报告（Security → Report a vulnerability）联系，不要直接在公开 Issue 中贴出细节。

## 升级与卸载

**升级**：

1. 退出 PixivDesk。
2. 把旧的 `PixivDesk.app` 移到别处备份。
3. 把新版复制到空位置，并执行 `codesign --verify --deep --strict` 验签。
4. 确认新版能正常启动后，再删除备份。

配置、钥匙串凭证、引擎和成品都在 App 包外，不受影响。

**卸载**：

1. 删除 `PixivDesk.app`。
2. 如需彻底清理，再删除 `~/Library/Application Support/PixivDesk/`（包括引擎和下载缓存）以及保存目录中的成品。
3. 在「钥匙串访问」中删除名为 `PixivDesk` 的条目。

## 开发与测试

```bash
.venv/bin/python -m pytest -q          # Python 单元测试（不联网）
bash packaging/test_login_helper.sh    # 登录窗口的纯逻辑单测（swiftc 断言式）
bash packaging/build_login_helper.sh   # 构建登录窗口，并检查架构、最低系统和链接库
```

目录结构：

```text
pixivdesk/core/       下载流程、凭证、合并、日志解析等核心逻辑（不依赖 Qt）
pixivdesk/gui/        PySide6 界面
helper/login_helper/  Swift 无痕登录窗口及其单测
packaging/            构建脚本、锁定依赖清单、图标生成脚本
tests/                pytest 测试
```

## 已知限制

- 仅支持 Apple Silicon；打包后的 App 需要 macOS 26.0 或更高，且未经公证。
- 下载引擎需要自行安装，没有自动安装或自动更新。
- 钥匙串访问授权与签名身份绑定。使用 ad-hoc 签名时，每次重新构建后首次读取凭证都可能再次弹出授权框，选择「始终允许」，或在当前版本中重新登录一次以重新建立归属即可（如需在重打包后免再次授权，可使用自签名证书固定签名身份，见上文）。
- 每次下载系列都会重新获取目录（正确性优先）。目前不支持并发下载。

## 许可证

PixivDesk 以 [MIT 许可证](LICENSE) 发布。

第三方依赖的许可证，以及分发打包产物时的注意事项（特别是 PySide6 / Qt 的 LGPLv3 义务），见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。下载引擎 `pixiv-novel-epub` 不属于本项目，适用其上游自己的条款。
