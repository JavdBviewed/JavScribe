# 第三方代码与许可说明

## jav-sub（Apache-2.0）

MOSS 识别链路中的以下文件来自 https://github.com/jaykwok/jav-sub （Apache-2.0），
按 Apache License 2.0 使用，许可全文见 `THIRD_PARTY_LICENSES/jav-sub-APACHE-2.0.txt`：

- `src/jav_scribe/core/moss/moss_mel.py`
- `src/jav_scribe/core/moss/moss_spec.py`
- `src/jav_scribe/core/moss/ggml_engine.py`
- `src/jav_scribe/core/moss/chunking.py`
- `src/jav_scribe/core/moss/planner.py`
- `src/jav_scribe/core/moss/vocalisation.py`
- `src/jav_scribe/core/moss/ja_style.py`
- `src/jav_scribe/core/moss/zh_style.py`
- `src/jav_scribe/core/moss/srt.py`

改动说明：调整为 JavScribe 的包内导入；`zh_style.py` 在未安装 opencc 时跳过繁简转换；
`srt.py` 使用本地原子写函数，不再依赖 jav-sub 的 core.paths；其余算法与常量保持原样。

翻译阶段（`translate.py`）与流水线（`asr.py`/`cache.py`/`pipeline.py`）为 JavScribe 自行实现，
其中提示词结构、分隔符批协议与译文校验思路参考了 jav-sub 的做法。

模型权重不随本仓库分发，需自行从模型作者处获取并遵守对应模型卡的许可。
