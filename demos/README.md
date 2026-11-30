# 两个合成 Demo Catalog

本交付包仅包含两个人工编写的合成 Catalog，均为 format_version: "0.2"。表名、业务规则和场景用于演示，不包含真实私有材料。未连接数据库、未执行 SQL、未调用真实 LLM。

| Demo | Catalog 路径 | Catalog ID | 节点 | 边 | 文本 | 来源版本 | SQL 版本 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| 仓库发运日报 | `dispatch/catalog` | `demo_dispatch_v2` | 3 | 3 | 7 | 5 | 3 |
| 仓储计费与月度对账 | `settlement/catalog` | `demo_settlement_v2` | 3 | 3 | 4 | 3 | 1 |

`dispatch/materials/` 附带发运 Demo 的合成输入材料，可以用于材料预览或另行生成流程试验；其中 SQL 含参数占位符，属于文本材料。来源出现位置中的 `materials/...` 是材料包内相对路径，不能视为 Catalog 内的来源快照路径。

结算 Demo 只有来源身份、版本和出现位置元数据，以及 `catalog/scripts/calc_invoice/v1.sql` 原生代码。仓库未提供其声明的 `materials/settlement_contract.md`、`materials/billing_schema.sql`、`materials/calc_invoice.sql` 三个材料原件；本交付包保持这个边界，没有补造原件或证据。此 Demo 适合多 Catalog 切换、图谱、资产、脚本预览和来源元数据展示，不适合验证完整原材料追踪流程。其 `static_checked` 等验证标记是合成样例已有的内容，不表示本次打包连接数据库验证过。

本轮只在交付副本重建结算库的 `INDEX.md`、`views/` 与 `checks/` 派生展示页，使其与当前版本的渲染格式一致。`kb.yaml`、`graph/`、`texts/`、`scripts/` 和 `sources/` 的权威文件字节保持不变。逐文件变更哈希和离线检查结果见 `../validation/demo-format-changes.json`。发运 Catalog 无需格式修改。

安装依赖、装配与启动按交付包根目录 README 执行。两个目录均可直接传入现有 `load_knowledge_assets(catalog_path)` 或由宿主加载工具载入；无须复制主项目的 `data/` 目录。打包检查已覆盖加载、引用完整性、拓扑投影、SQL 内容哈希及派生视图一致性，没有执行 Agent 问答或业务质量评测。
