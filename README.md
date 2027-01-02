# JavScribe

**JAV 视频字幕自动生成** — 日文识别、翻译、字幕写回，全部在本机桌面应用里完成。

## 最新版下载

<!-- release-latest:client -->
🖥️ **JavScribe Client**（桌面客户端）v0.4.1：[Windows 安装包](https://github.com/JavdBviewed/JavScribe/releases/download/client-v0.4.1/jav-scribe-client-0.4.1-win-x64-setup.exe) · [Windows 便携版](https://github.com/JavdBviewed/JavScribe/releases/download/client-v0.4.1/jav-scribe-client-0.4.1-win-x64-portable.exe) · [Linux AppImage](https://github.com/JavdBviewed/JavScribe/releases/download/client-v0.4.1/jav-scribe-client-0.4.1-linux-x64.AppImage) · [Linux deb](https://github.com/JavdBviewed/JavScribe/releases/download/client-v0.4.1/jav-scribe-client_0.4.1_amd64.deb) · [全部资产](https://github.com/JavdBviewed/JavScribe/releases/tag/client-v0.4.1)

## 形态

- **一个桌面应用**（Electron 外壳 + 内置本地处理核心 `JavScribeCore`）：扫描/监听本机目录、ffmpeg 提取音轨、任务队列、字幕整理与写回、本地归档与日志。
- 模型统一通过 **设置 → 模型** 里的「模型供应商」接入（OpenAI 兼容接口），按用途分配：转写、翻译、可选校对。配置说明见 [docs/models.md](docs/models.md)。
- MOSS 等模型由用户自行封装为兼容接口后作为供应商填入；应用不内置模型权重、显卡推理或 Docker 部署。
- 侧边栏保留 **生成字幕 / 字幕任务 / 设置** 三个页签；本机设置按类别分为：模型、字幕与翻译、文件与监听、任务与性能、存储与清理、更新与日志。

## 开发

```bash
# 前端（TypeScript / Electron）
pnpm install
pnpm typecheck
pnpm test:unit:client
pnpm build:desktop        # 只构建桌面壳（测试用 mock 核心）

# 本地处理核心（Python）
.venv/bin/python -m pytest tests -q

# 发布打包：先构建核心可执行文件，再打安装包
pnpm build:core           # PyInstaller：Windows 得 dist/JavScribeCore.exe，Linux 得 dist/jav-scribe-core
pnpm build:release:win    # 或 build:release:linux（内部已包含 build:core）
```

`jav-scribe-serve.spec` 只负责把本地核心打成单个可执行文件，安装包会把它放进应用资源目录，桌面端启动时自动拉起；文件保留原名以便沿用既有 PyInstaller 配置。

## 目录

| 路径 | 说明 |
|---|---|
| `client/` | 桌面端界面、Electron 主进程与本地处理核心的衔接 |
| `src/jav_scribe/` | 本地处理核心：配置、扫描、音轨提取、转写/翻译、字幕写回 |
| `scripts/` | 构建、打包、版本校验脚本 |
| `tests/` | 本地处理核心测试 |
| `config/jav_scribe.example.json` | 本地核心配置示例（供应商 / 用途 / 字幕与翻译） |

## 版本与分支

- 当前版本 `0.4.2`，`package.json`、`pyproject.toml`、`src/jav_scribe/__init__.py` 三处对齐（`pnpm check:version`）。
- `main`：单体桌面版；`archive/pre-monolith`：改造前（服务端 + 客户端双形态）的存档。

## 致谢与许可

- 基于 [**JAVSubTool**](https://github.com/maudslice/JAVSubTool)（maudslice，MIT）二次开发，原作者版权保留
- 识别分块、整理与字幕渲染中的部分算法思路参考 [**jav-sub**](https://github.com/jaykwok/jav-sub)（Apache-2.0，许可全文见 `THIRD_PARTY_LICENSES/`）
- 模型权重不随本仓库分发，由用户通过自己的模型供应商提供
- JavScribe 本体：**MIT**（见 [LICENSE](LICENSE)）
