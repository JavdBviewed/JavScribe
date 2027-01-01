"""字幕链路：识别（供应商转写）→ 整理 → 翻译（供应商 chat）→ 排版/渲染。

识别与翻译的模型都由「设置 → 模型」里配置的供应商提供；分块逻辑与字幕
整理（planner/vocalisation/ja_style/zh_style/srt）来自 jav-sub（Apache-2.0），
许可与来源说明见仓库文档。
"""
