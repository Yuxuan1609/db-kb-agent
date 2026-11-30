# 知识库业务后端

本目录保存业务插件和相关配置：

- `plugins/db_kb/`：Catalog 资产装载、查询、修改、证据、分片处理与前端业务视图 API。
- `plugins/catalog_builder/`：`catalog_builder` 预处理工具与 `catalog_finalize` 分阶段工具。主控主持派发、报告审阅和后段推进，工具不暗中启动另一套主控。
- `config/`：Catalog 生成阶段默认值。
- `scripts/`：原工程业务辅助入口，使用时需在装配后的运行目录执行。

此后端是宿主内加载的业务扩展，沿用同一 Python 进程、配置加载器及日志体系。它没有独立数据库服务或单独 HTTP 端口。

`catalog_builder/prompts/workflow.md` 与 `append.md` 由工具按需复制到会话的 `.cognitive/snippets/` 并启用。不要把材料专属映射固化为通用提示规则。

本目录的 `requirements.txt` 补列 DOCX / PDF 解析所需依赖；从包根安装总清单即可。先装配再运行，步骤见 `../docs/USAGE.md`。文档 Schema helper 与结算样例的材料缺失见 `../docs/DELIVERY.md`。
