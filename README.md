# JavScribe

**JAV 视频字幕自动生成** — 日文识别、翻译、字幕写回，全部在本机桌面应用里完成。

> **0.4.0 迁移中**：JavScribe 正从「服务端 + 客户端」两个产品形态合并为一个桌面应用。`web/` 工作台、Docker 服务端与多服务端调度已从 `main` 移除，旧实现保留在 `archive/pre-monolith` 分支。

## 目标形态

- 一个桌面应用（Electron 外壳 + 内置本地处理核心）：扫描/监听本机目录、ffmpeg 提取音轨、任务队列、字幕整理与写回、本地归档与日志。
- 模型统一通过 **设置 → 模型** 里的「模型供应商」接入（OpenAI 兼容接口），按用途分配：转写、翻译、可选校对。
- MOSS 等模型由用户自行封装为兼容接口后作为供应商填入，应用不内置模型权重与推理环境。
- 侧边栏只保留 **生成字幕 / 字幕任务 / 设置** 三个页签；本机设置按类别分为：模型、字幕与翻译、文件与监听、任务与性能、存储与清理、更新与日志。

## 开发

```bash
# 前端（TypeScript / Electron）
pnpm install
pnpm typecheck
pnpm test:unit:client
pnpm build:desktop

# 本地处理核心（Python）
.venv/bin/python -m pytest tests -q
```

## 目录

| 路径 | 说明 |
|---|---|
| `client/` | 桌面端界面、Electron 主进程与本地处理核心的衔接 |
| `src/jav_scribe/` | 本地处理核心：配置、扫描、音轨提取、识别/翻译、字幕写回 |
| `scripts/` | 构建、打包、版本校验脚本 |
| `tests/` | 本地处理核心测试 |

## 版本与分支

- 当前版本 `0.4.0`，`package.json`、`pyproject.toml`、`src/jav_scribe/__init__.py` 三处对齐（`pnpm check:version`）。
- `main`：单体化改造进行中；`archive/pre-monolith`：改造前（服务端 + 客户端双形态）的存档。

## 致谢与许可

- 基于 [**JAVSubTool**](https://github.com/maudslice/JAVSubTool)（maudslice，MIT）二次开发，原作者版权保留
- 字幕引擎：[**TransWithAI ChickenRice**](https://github.com/TransWithAI/Faster-Whisper-TransWithAI-ChickenRice)（MIT）；模型权重不在本仓库
- 修复引擎：[**JASNA**](https://github.com/Kruk2/jasna)（**AGPL-3.0**）——仅外部调用用户自装的 jasna-cli，不打包不分发
- JavScribe 本体：**MIT**（见 [LICENSE](LICENSE)）
