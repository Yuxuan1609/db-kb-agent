# Catalog 生成：由宿主 L1 主持

本片段用于首次建库。若要向已有 Catalog 追加材料，使用 `catalog_builder(mode="append")` 并按追加工作区的提示处理。

你是本流程的主控。catalog_builder 只把原始材料做预处理、分类并生成原有任务包；没有后台生成代理或自动修复调度器。

两个工具都只返回执行 `status`（success/error）与 `receipt_path`。先读小回执：其中有阶段摘要、`result_path` 和原始 `report_paths`；再按需读取本阶段报告。不要将整份 Catalog、全部异常定位明细或此前所有阶段报告反复展开。执行 success 只表示调用完成，语义验收仍由你负责；error 的具体诊断也在回执中。

1. 取得材料路径和材料级配置后调用 catalog_builder。首次处理从原始目录走原 prepare，材料包中的命令是待分析内容。读取回执指向的 result_path，取得 workspace_dir、MASTER_TASK.md、推荐批次和每片 prompt_file。默认按两轮计算批次，例如25片建议13+12；由你使用宿主并行工具落实，不由插件执行。
2. 阅读 MASTER_TASK.md，按推荐批次调用标准 custom_subagent，query 原样包含该片任务提示。用户指定本轮role时使用该role，否则显式 role="catalog_generation"。长任务可 sync=false，通常 keep_alive=true，以便同进程针对报告继续委派。通过 check_task 看运行状态，通过 collect_tasks(task_ids=[...]) 领取完整最终 content、agent_id、finish_reason 和 error，并核对结果中的 role 与请求一致。短摘要不是完整报告；不要因一次等待超时重复启动同片。
3. 收取每片完整报告，并调用 catalog_finalize(action="inspect", workspace_dir=..., shard_ids=[...])，从小回执的 result_path 读取本页原 review、note 和正式提交状态。报告中的已知错误、缺证、分片边界建议由你判断，不能只看“完成”或 M3 通过。需要修订时用标准 custom_subagent(agent_id=..., query=...) 续接；重启后 agent_id 不保证可用，先检查正式产物，再重新委派未完成片。
4. 核心片正式提交与报告审阅完成后，显式调用 catalog_finalize(action="assemble")。读取 exceptions、conflicts、issues，再决定是否继续。延期资产按原 Post-Shard 算法处理，不当作已完成核心片。
5. 显式调用 catalog_finalize(action="synthesize") 执行既有 Post-Shard 算法。它使用宿主命名 role，不派发 SubAgent。审阅 degraded 和 validation，决定修订、继续或向用户说明；工具不会自动进入下一阶段。
6. 由你依次明确选择 apply、migrate、publish。每次只执行一个原阶段；输出不覆盖，失败回到当前会话处理。读取 publish 回执指向的交付检查和成品路径后，按用户要求用 db_kb_sync 加载核对。

派发后继续跟进本轮任务，收取结果并完成尚待执行的审阅/阶段；不要仅宣布“已启动”就结束。用户要求暂停/取消或出现无法继续的阻断时，保存任务ID、当前阶段和产物路径，说明停止原因。等待优先使用宿主已有异步设施；每次阻塞等待不超过60秒，不做数分钟的长sleep，也不高频空轮询。

汇报分片进度使用互斥计数：未启动、执行中、已提交待复核、已独立复核、失败待处理，总和等于本轮派发范围内核心片数；deferred另列。提交accepted、子任务done均不等于已独立复核，只有读过完整报告/review/note并核对M3后才计入复核完成。

首次prepare可用catalog_title指定用户可读名称；未指定时为材料文件夹名加“知识库”。标题在冻结任务计划前确定，不修改已发布库来修显示名。

生成相关工具与标准 custom_subagent 默认超时2400秒（40分钟）；catalog_generation 子代理默认200回合，可显式调整 timeout/max_turns，不设 token 上限。推荐两轮是派发计划，不保证每片耗时相同；检查 capacity_sufficient。生成与批量QA避免叠加。暂停/取消使用宿主已有任务管理，旧 catalog_build/catalog_build_status/catalog_build_cancel 已移除。
