# 模型与供应商配置

JavScribe 本体不内置任何模型，也不要求本机显卡或推理环境。转写、翻译和可选的校对都通过你在
**设置 → 模型** 里配置的 OpenAI 兼容供应商调用。

## 用途与接口

| 用途 | 调用接口 | 要求 |
|---|---|---|
| 转写（必填） | `POST {base_url}/audio/transcriptions` | 返回带时间段的 `segments`（每条含 `start`、`end`、`text`，可选 `speaker`）；`response_format=verbose_json` |
| 翻译（必填） | `POST {base_url}/chat/completions` | 支持 JSON 输出（严格 JSON Schema 可在设置里关闭） |
| 校对（可选） | `POST {base_url}/chat/completions` | 留空即不做第二遍校对 |

- `base_url` 填写到 `/v1` 即可（例如 `http://192.168.0.157:8000/v1`），应用会自行拼接具体路径。
- 长音频由应用按停顿切片，逐块发给转写接口后拼回时间轴；切片结果按供应商+模型+切片内容缓存。
- MOSS 等模型本身没有统一的 OpenAI 接口时，由你自己在外面套一层兼容接口再填进这里。
- 接口 Key 只保存在本机配置文件里，设置页读取时按 `***` 打码。

## 配置结构（`~/.jav_scribe/config.json`）

设置页会维护这份配置；也可参考 [jav_scribe.example.json](../config/jav_scribe.example.json)。

```json
{
  "providers": [
    { "id": "relay-main", "name": "我的中转站", "base_url": "https://relay.example.com/v1", "api_key": "..." }
  ],
  "roles": {
    "transcription": { "provider": "relay-main", "model": "MOSS-Transcribe" },
    "translation": { "provider": "relay-main", "model": "Qwen4-35B-A3B-Uncensored" },
    "proofread": { "provider": "", "model": "" }
  }
}
```

同一个供应商可以同时承载多个用途；也可以给不同用途分别配置供应商。

## 转写接口约定示例

```http
POST /v1/audio/transcriptions
Content-Type: multipart/form-data

file=@chunk-001.wav; model=MOSS-Transcribe; response_format=verbose_json; language=ja
```

返回示例：

```json
{
  "text": "こんにちは 世界",
  "segments": [
    { "start": 0.0, "end": 2.5, "text": "こんにちは", "speaker": "S1" },
    { "start": 2.5, "end": 5.0, "text": "世界" }
  ]
}
```

只返回整段文本、没有 `segments` 的接口无法生成字幕，任务会明确失败并提示。
