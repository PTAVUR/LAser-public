# 本地小模型与 LoRA 适配器

> 状态：适配器权重**不随本仓库分发**。两个适配器均已公开发布到 Hugging Face：
> - 状态压缩 `state-tag-v1`：<https://huggingface.co/AUVR/sublaser-state-tag-v1>
> - 失败归因 `failure-v2`：<https://huggingface.co/AUVR/sublaser-failure-v2>
> - 统一入口（Collection）：<https://huggingface.co/collections/AUVR/sub-laser-6b1caa6a12c6bd26d138cc56>

## 它是什么

LAser 的本地小模型是可选项，底座是 **Gemma 4 E2B（4bit）**。它不负责写方案、答题或生成图表，只在三个地方做“判断题”：

| 用途 | 适配器 | 说明 |
|---|---|---|
| 长对话状态压缩 | `state-tag-v1` | 把对话压成 `【已完成】/【待办】/【约束】` |
| 失败归因 | `failure-v2` | 把错误归到 `args / file / perm / net / dep / timeout / output` |
| 请求等价判定 | 无独立适配器 | 可选，默认关闭 |

两个适配器都是 **LoRA**：

- 基座：`google/gemma-4-E2B-it`（实际按 `unsloth/gemma-4-E2B-it-unsloth-bnb-4bit` 4bit 加载）
- rank / alpha / dropout：`16 / 16 / 0.05`
- 任务类型：`CAUSAL_LM`
- 每个 `adapter_model.safetensors` 约 **115 MB**
- 不是完整模型，必须和底模一起加载

## 为什么不在 GitHub

`adapter_model.safetensors` 超过 GitHub 单文件 100 MiB 的上限；而且权重是 Gemma 4 的衍生作品（Apache 2.0），与代码仓的 MIT 分开授权更清楚。权重已托管在 Hugging Face，GitHub 只保留说明和代码。

## 目录结构

下载适配器后，放到 Sub-LAser 的：

```text
<Sub-LAser>/models/lora/
├─ state-tag-v1/
│  ├─ adapter_config.json
│  └─ adapter_model.safetensors
└─ failure-v2/
   ├─ adapter_config.json
   └─ adapter_model.safetensors
```

`tools/state_service.py` 会先加载底模，再按需挂载适配器。`tokenizer.json`、`chat_template.jinja` 是可选的；服务实际读取底模自带的 tokenizer。

## 加载示例

```python
from transformers import AutoModelForCausalLM
from peft import PeftModel

base = AutoModelForCausalLM.from_pretrained(
    "unsloth/gemma-4-E2B-it-unsloth-bnb-4bit",
    device_map="auto",
)
model = PeftModel.from_pretrained(base, "<adapter-repo-or-local-dir>")
model.eval()
```

## 语音转写不依赖适配器

LAser 的语音输入使用 Gemma 4 E2B 的**底模音频塔**，转写时会临时关闭状态适配器。因此：

- 只做语音转写：不需要 `state-tag-v1` 或 `failure-v2`；
- 要做长对话压缩：需要 `state-tag-v1`；
- 要做失败归因：需要 `failure-v2`。

## 许可

底模 Gemma 4 E2B 由 Google 以 **Apache License 2.0** 发布
（[Gemma 4 license](https://ai.google.dev/gemma/docs/gemma_4_license)）。
`state-tag-v1`、`failure-v2` 作为其衍生作品，同样按 Apache 2.0 分发；
HF 模型仓根目录附 `LICENSE` 全文。底模 `gemma-4-E2B-it` 归 Google 所有，
"Gemma" 是 Google 商标，仅作描述性使用。

LAser 的代码采用 MIT；MIT 不覆盖适配器权重或底模。

## 联系

发布、许可或侵权问题：**alan_olav@qq.com**
