# AGENTS.md — DB-KB Agent 开发指引

## 1. 架构红线

- **单层主控 + 子代理架构**：宿主仅保留 `L1` (`L0_5_1Manager`) 与 `custom_subagent` (`SubAgent`)，严禁重新引入已移除的 `L2`/`L3` 层、自学闭环 (`Philosophy`/`FlexibleKnowledge`/`SkillLayer`) 或重型本地向量库 (`txtai`)。
- **插件双挂载约定**：业务领域扩展统一放在 `plugins/<plugin_name>/` 下，通过 `core/plugin_registry.py` 注册。默认 `mount_to_main=True` 且 `mount_to_subagent=True`，使主控 `L1` 和并发 `custom_subagent` 共享同一套受控业务工具。
- **配置与日志规范**：统一通过 `core/config_loader.py` 读取 `config.yaml`，通过 `core/logger.py` 记录结构化日志。

## 2. 测试约定

- 默认回归测试：`python -m pytest tests/ -q`（零真实 LLM 调用，毫秒级完成）。
- 每次修改 `core/`、`capability/`、`plugins/` 或 `web/` 后，必须运行 `pytest`；涉及行为、工具契约或交付格式变更时，同步更新 `docs/` 下对应工程文档。
- 当前工程文档入口为 `docs/README.md`。旧 `MAINTAIN.md` 已清理，历史内容从 Git 追溯。
- 新增或调整面向操作者的建库设置时，更新 `docs/CATALOG_SETTINGS.md`，列出入口、默认值、生效时机和示例，并保留 README 与操作指南的链接。
