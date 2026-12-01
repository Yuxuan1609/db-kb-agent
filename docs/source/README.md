# DB-KB Agent

基于 `cognitive-agent` 裁剪构建的**轻量化单层主控 (`L1`) + 子代理 (`custom_subagent`) + 插件化宿主框架**，用于从使用者提供的材料中建立领域知识库。

知识库以**业务知识、数据库结构、维护与数据探查脚本**为核心。具体业务域、主题、脚本用途和可回答的问题由材料及使用者补充信息决定。项目交付可复用的系统与方法论；单个材料包用于验证和压力测试。

当前推进阶段：**传统输入式 Agent 工作台与 Catalog 生成插件整合**。React 工作台提供三栏会话界面；`catalog_builder` 只完成原材料预处理、分类和任务包生成，由主代理逐片处理，或在允许并行时分工并审阅报告，`catalog_finalize` 每次执行主代理明确选择的一个后段动作。审阅入口与互动式前端留到下一阶段，基础算法保持现有基线。当前范围见[整合 checklist](docs/engineering/catalog_builder_host_integration_v1.md)，开发构建见[前端 README](web/app/README.md)，工程文档入口为 [docs/README.md](docs/README.md)。

## 核心架构特性

1. **极简宿主内核 (`core/` + `capability/`)**
   - **单层主控 (`L1` / `L0_5_1Manager`)**：负责用户交互、SOP 编排与工具调度。
   - **受管子代理 (`custom_subagent`)**：支持 `sync` / `batch` / `async` 三态并发，复用 `sub_registry` 工具白名单。
   - **插件双挂载中心 (`core/plugin_registry.py`)**：插件注册的工具默认同时挂载到主控 `ToolRegistry` (`main`) 与子代理 `sub_registry`，并支持向 `L1` 动态注入系统提示词片段与向 FastAPI 挂载独立路由。
   - **工程化基础设施**：保留完整的 SQLite 会话树 (`SessionStore` 头/块管理)、检查点恢复 (`Checkpoint`)、上下文压缩 (`Compact`)、SSE 流式事件总线与多轮对话 + 控制面板式 WebUI (`web/static/`)。

2. **数据库知识库插件 (`plugins/db_kb/`)**
   - 以 **DataObjectNode、ObjectRelationEdge、TextAsset** 三类一等逻辑资产组织知识，配合 Domain 导航、管道子图和来源证据。
   - **文档内存化引擎**：磁盘资产经 `KBWorkspace` 加载为共享内存对象，工具与静态交付共享语义投影，保留旧卡片兼容能力。
   - **四态溯源与人工反馈闭环**：`[事实|出处]`、`[推断|出处]`、`[待确认#QID]`、`[人工确认|锁定]`，配合内存写锁保护。
   - 已提供材料盘点、SQL 大纲、多格式读取、业务域与卡片维护、问题回填、lint，以及 v0.2 资产查询与加工工具。读取可靠性、证据约束和验收能力仍需按新规范完善，见 [工程推进计划](docs/engineering/roadmap.md)。

可以直接告诉主代理“你自己逐片做”或“允许子代理并行”。切片大小、两个阅读系数和可复制的 256K 示例见[建库配置单](docs/CATALOG_SETTINGS.md)。

## 快速启动

生成使用 [`config.yaml`](config.yaml) 的 `catalog_generation_llm` 命名 role：Ark Coding、`deepseek-v4.1-flash`、thinking low，不设 token 上限，主模型和其他子代理的默认 role 不变。[`config/catalog_builder.yaml`](config/catalog_builder.yaml) 只保存业务阶段默认值。建库后按需启用宿主工作流片段；L1 使用标准任务查询和子代理报告推进流程。生成相关工具及子代理默认超时40分钟，分片默认建议两轮（25片为13+12），宿主任务池容量16。此版本尚未进行真实宿主最终验收。

```bash
# 运行测试
python -m pytest tests/ -q

# 在 http://127.0.0.1:8080 启动 WebUI 工作台
python scripts/web_app.py --host 127.0.0.1 --port 8080
```

## 当前工程文档

- [工程推进计划](docs/engineering/roadmap.md)：目标、四阶段产物、阶段出口与实现待办。
- [阶段1交付规范](docs/design/knowledge_delivery_v1.md)：知识库内容、文件组织、证据、脚本及增量维护约定。
- [阶段1成品样例](docs/examples/material_driven_kb/README.md)：合成材料与手工制作的知识库，用于检视交付形态。
- [文档索引与历史设计](docs/README.md)：文档状态和阅读顺序。
