# Catalog 建库配置单

## 第一次使用，先选谁来做

| 你希望怎样处理材料 | 可以直接对主代理说 | 配置开关 |
| --- | --- | --- |
| **主代理串行**。只有一个助手，或者你希望它逐片完成 | “用 256K 单代理模式建库，你自己按清单一片一片做。” | `supports_subagents: false` |
| **允许子代理并行**。环境支持多个助手，希望独立分片能同时处理 | “用 256K 并行模式建库，独立的分片可以分给子代理。” | `supports_subagents: true` |

日常使用时，告诉主代理材料放在哪里即可。它负责列待办、运行命令、保存进度和汇报结果。上面的说法只选择本轮模式。如果想让每次新建任务都采用同一设置，编辑运行目录中的 `config/catalog_builder.yaml`；公开交付包通常是 `runtime/config/catalog_builder.yaml`。找到已有的 `catalog_builder:`，将下方示例的 `execution_profile:` 段放在它下面。

## 每次读多少材料

“上下文窗口”是模型一次能处理的总量。提示词、聊天历史和回答也要用这部分空间，所以给原文留一个比例即可。使用 256K 模型时可以先照抄 0.25 和 0.50。

省略整个 `execution_profile` 时沿用原切法。配置了至少一个字段后，其余字段按下表补齐。

| 想调整什么 | `execution_profile` 字段 | 启用后的默认值 | 作用 |
| --- | --- | --- | --- |
| 模型上下文窗口 | `context_tokens` | `256000` | 填部署模型的窗口大小，整数，至少 1024。供切片器计算预算使用。 |
| 每批材料的目标大小 | `target_fraction` | `0.25` | 窗口乘此系数得到软目标。长证据可以占用目标以上的空间，小批次可以提前结束。 |
| 每批材料的最大体积 | `max_fraction` | `0.50` | 窗口乘此系数得到单次阅读上限。超长原文按位置分批读取，由同一分片汇总。 |
| 谁来执行分片 | `supports_subagents` | `true` | 宿主支持并行可用 `true`。设为 `false` 后，建库给主代理生成串行 TODO，每次处理一片。 |

两个系数须满足 `0 < target_fraction <= max_fraction < 1`，算出的阅读上限至少为 128。预算按原文字符和区间标记保守估算，用于控制一次读入的材料量。模型选择与会话历史占用另由宿主管理。

### 可复制的 256K 配置

**主代理串行**

```yaml
catalog_builder:
  execution_profile:
    supports_subagents: false
    context_tokens: 256000
    target_fraction: 0.25
    max_fraction: 0.50
```

**允许子代理并行**

```yaml
catalog_builder:
  execution_profile:
    supports_subagents: true
    context_tokens: 256000
    target_fraction: 0.25
    max_fraction: 0.50
```

两种模式的阅读大小相同。目标系数 0.25 表示每批尽量读 256,000 × 25% = **64,000** 个估算材料 token；上限系数 0.50 表示单批最多 **128,000**。如果只希望每批再小一点，例如目标和上限改为 0.125 和 0.25，同一个模型的目标和上限就变成 **32,000 / 64,000**。修改这两个系数不会更换模型。

**仅覆盖一次。** 首次调用 `catalog_builder` 时可以传 `execution_profile`。例如传 `{"execution_profile":{"supports_subagents":false}}` 就只覆盖执行方式，窗口和系数继续取部署配置或上表默认值。

宏观分组算法 `macro_workload` 和 `macro_anchor_cost` 也使用容量参数。如果材料配置显式指定了 `clustering_parameters.macro_char_comfort`，分组软目标沿用该值，阅读批次仍使用上表的两个系数。

**何时生效。** 新建库在首次 `prepare` 时保存设置。同一工作区续跑沿用首次参数。要用新参数重切同一批材料，请指定新的 `workspace_dir`。追加可在本次 `mode: append` 的 `prepare` 中设置阅读预算和执行方式。

**如何核对。** 在建库准备完成后的 `workspace.json` 查看实际采用的 `execution_profile`。启用容量模式后，可打开 `dispatch/TODO.md` 查看逐片阅读批次。单代理模式的准备回执还会返回 `recommended_parallelism: 1`。
