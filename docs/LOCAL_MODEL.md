# 本地小模型与 LoRA 适配器

> 状态：适配器权重**不随本仓库分发**。计划发布到 Hugging Face；发布后会把两个模型页链接补到这里。

## 它是什么

LAser 的本地小模型是可选项，底座是 **Gemma 4 E2B（4bit）**。它不负责写方案、答题或生成图表，只在三个地方做“判断题”：

| 用途 | 适配器 | 说明 |
|---|---|---|
| 长对话状态压缩 | `state-tag-v1` | 把对话压成 `【已完成】/【待办】/【约束】` |
| 失败归因 | `failure-v1` | 把错误归到 `args / file / perm / net / dep / timeout / output` |
| 请求等价判定 | 无独立适配器 | 可选，默认关闭 |

两个适配器都是 **LoRA**：

- 基座：`unsloth/gemma-4-E2B-it-bnb-4bit`
- rank / alpha / dropout：`16 / 16 / 0.05`
- 任务类型：`CAUSAL_LM`
- 每个 `adapter_model.safetensors` 约 **115 MB**
- 不是完整模型，必须和底模一起加载

## 为什么不在 GitHub

`adapter_model.safetensors` 超过 GitHub 单文件 100 MiB 的上限；而且它是 Gemma 4 的衍生作品，不适合塞进 MIT 代码仓库的历史。计划用 Hugging Face 托管权重，GitHub 只保留说明和代码。

## 目录结构

下载适配器后，放到 Sub-LAser 的：

```text
<Sub-LAser>/models/lora/
├─ state-tag-v1/
│  ├─ adapter_config.json
│  └─ adapter_model.safetensors
└─ failure-v1/
   ├─ adapter_config.json
   └─ adapter_model.safetensors
```

`tools/state_service.py` 会先加载底模，再按需挂载适配器。`tokenizer.json`、`chat_template.jinja` 是可选的；服务实际读取底模自带的 tokenizer。

## 加载示例

```python
from transformers import AutoModelForCausalLM
from peft import PeftModel

base = AutoModelForCausalLM.from_pretrained(
    "unsloth/gemma-4-E2B-it-bnb-4bit",
    device_map="auto",
)
model = PeftModel.from_pretrained(base, "<adapter-repo-or-local-dir>")
model.eval()
```

## 语音转写不依赖适配器

LAser 的语音输入使用 Gemma 4 E2B 的**底模音频塔**，转写时会临时关闭状态适配器。因此：

- 只做语音转写：不需要 `state-tag-v1` 或 `failure-v1`；
- 要做长对话压缩：需要 `state-tag-v1`；
- 要做失败归因：需要 `failure-v1`。

## 许可

`state-tag-v1`、`failure-v1` 是 Gemma 4 的衍生作品，受
[Gemma Terms of Use](https://ai.google.dev/gemma/terms) 和
[Gemma Prohibited Use Policy](https://ai.google.dev/gemma/prohibited_use_policy) 约束。
它们**不是 MIT**。底模 `gemma-4-E2B-it` 归 Google 所有。

LAser 的代码采用 MIT；MIT 不覆盖适配器权重或 Gemma 底模。

## 联系

发布、许可或侵权问题：**alan_olav@qq.com**
