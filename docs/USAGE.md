# 使用说明

## 1. 装配与配置

以下命令均在交付包根目录执行，示例使用已创建的 `.venv`。`tools/assemble.py` 将各组件复制到独立的 `runtime/`，还原源码所需的目录结构。请使用新的目标目录；已有运行目录中的本地配置、会话和修改应先备份，勿把重新装配当作日常启动步骤。

```powershell
.\.venv\Scripts\python.exe tools\assemble.py --target .\runtime
Copy-Item configuration\.env.example runtime\.env
```

编辑 `runtime/.env`，不要在值两侧加引号：

```dotenv
DEEPSEEK_API_KEY=自行填写
CATALOG_GENERATION_API_KEY=自行填写
```

宿主只在环境变量未设置时读取 `.env`；进程环境中已有同名变量时，以进程环境为准。更改配置后重新启动服务。

`runtime/config.yaml` 主要配置：

| 配置 | 用途 |
| --- | --- |
| `main_llm` | L1 主控模型 |
| `auxiliary_llm` | 常规子代理和辅助模型 |
| `catalog_generation_llm` | Catalog 生成使用的命名 role；密钥取 `CATALOG_GENERATION_API_KEY` |
| `llm_assignment` | 各消费者到命名 role 的默认映射 |
| `plugins` | 启用 `db_kb` 和 `catalog_builder` 两个插件 |
| `catalog_library.roots` | 仅发现本包的两个 Demo Catalog |
| `paths` | 运行数据与日志目录 |
| `runtime.web_port` | 默认端口 8093 |

本包沿用当前模型角色和业务默认值；如账户不支持模板中的模型名或地址，应同步修改供应方配置。无须设置输出 token 上限。

## 2. 启动与切换 Demo

```powershell
.\.venv\Scripts\python.exe tools\start.py --runtime .\runtime --demo dispatch --port 8093
```

`--demo dispatch` 选发运库，`--demo settlement` 选结算库。也可在前端 Catalog 选择器中切换这两个库。停服使用终端的 Ctrl+C；再次运行启动命令会继续使用该运行目录。

- `/`：传统输入式会话工作台，提供会话、主控对话、任务与资产速览。
- `/#/atlas`：独立知识图谱大屏。
- 审阅中心与互动式前端仍受当前工程阶段限制，参考文档中更远期的设计不等于已交付功能。

首次创建会话时，将工作目录 / home 设置为 `runtime/session-home` 的**绝对路径**。宿主的文件、终端及按需提示词片段与会话工作目录关联；未设置时会回退用户主目录。不要把原开发工程设为交付测试会话的工作目录。

无需密钥检查页面时，启动命令追加 `--dump`。该模式打印提示词并使用替身模型，只验证运行连通性。

## 3. 建库与追加

主控使用 `catalog_builder` 完成材料预处理、分类及分片任务包准备，再主持分派与报告审阅；`catalog_finalize` 每次只执行主控明确选择的一个后段动作。大任务使用标准 `custom_subagent`，单片且简单的追加可由主控直接处理。

可以在配置好模型后，用新会话提交类似请求：

> 请用这里的合成材料创建一个新的 Catalog：材料目录为【绝对路径】，输出工作目录为【新的绝对路径】。先做小样本，按工具回执推进。

合成输入材料位于 `demos/dispatch/materials/`。建议将其复制到单独的运行材料目录，输出使用新的目录。前端已带的 Demo Catalog 可直接浏览；若测试追加，请复制一份 Demo Catalog 作为目标，以便保留初始样例。

> 请把【新材料绝对路径】追加到【目标 Catalog 副本绝对路径】，先检查准备回执，再处理并发布。

生成工具默认按需启用宿主工作流片段，源文件在插件 `prompts/workflow.md`、`prompts/append.md`。片段保存到该会话 home 下的 `.cognitive/snippets/`；启用状态按会话生效。

本次交付检查不包含真实 LLM 建库、追加质量评估或 18 题 QA。若自行发送上述请求，会产生模型调用与费用。Catalog 中附带的 SQL 是证据或演示代码，普通浏览与离线自检不连接数据库执行 SQL。

## 4. 前端开发

运行已构建前端无需 Node。如需修改源码，先启动后端 8093，再执行：

```powershell
Set-Location runtime\web\app
npm ci
npm test
npm run dev
```

开发页默认 `http://127.0.0.1:5173/static/`，`/api` 代理到 8093。`npm run build` 生成当前目录的 `dist/`；`npm run publish:local` 直接更新相邻的 `runtime/web/static/`，随后刷新宿主页面。日常修改放在运行副本，保留交付分件用于清单校验。

## 5. 离线检查与常见问题

以下返回交付包根目录执行；如果刚完成前端开发步骤，先运行 `Set-Location ..\..\..`。

```powershell
.\.venv\Scripts\python.exe tools\verify_runtime.py --runtime .\runtime
```

离线检查不调用真实 LLM。实际交付验证结果以 `validation/` 中的记录为准。

包内 `validation/tests/` 保存本版本测试，装配到 `runtime/tests/`。需要完整 Python 回归时，在包根安装开发依赖后执行：

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
.\.venv\Scripts\python.exe tools\run_tests.py --runtime .\runtime
```

默认回归不调用真实 LLM。`run_tests.py` 仅在测试子进程里注入无效的占位密钥，满足少量只构造 SDK 客户端的测试，不改 `.env` 或运行配置。直接执行 `python -m pytest tests/ -q` 时也需在测试进程设置非空的 `CATALOG_GENERATION_API_KEY`；否则构造客户端的用例会因脱敏后的空密钥失败。依赖未随包附带的历史材料 / 完整 Catalog 的用例可能跳过，不能用这些跳过项宣称完整业务库已复验。

- **目录里没有 Catalog**：检查 `runtime/config.yaml` 的 `catalog_library.roots`，保留装配后的 Demo 路径。
- **API 密钥错误**：检查 `.env` 变量名、当前进程的同名环境变量及对应 role 的供应方地址。
- **模型不可用或超时**：核对模型名、账户权限和供应方响应；替身模式通过不代表真实模型可用。
- **前端改动未显示**：源码构建后，还需更新正在运行的 `runtime/web/static/`。
- **PDF / DOCX 导入失败**：先确认安装本包 `requirements.txt`；扫描版 PDF 的 OCR 还需可选依赖与凭据。
- **结算 Demo 无法打开原始材料**：这是本包记录的已有样例材料缺失，参见交付说明；不要据此补造证据。
