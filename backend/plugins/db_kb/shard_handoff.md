# 分片工作手册

先看本轮 MASTER_TASK.md。主代理串行时，由当前会话逐片完成。允许子代理并行时，每片由一位执行者负责。包内有 TODO.md 时，两种模式都按本片清单逐批读取、保存草稿；请在本片 work 下按 TASK.md 中的命令执行。

## 新版管道包（shard-delivery/3）

先按本片 TASK.md 进入 work，版本以冻结模板为准。新计划 2.0 使用本节流程；下方旧包说明继续用于 shard-delivery/1、2 的重放。

context.json 与 materials.json 是磁盘冻结索引，包含机器核验所需的完整事实，不作为整篇提示词阅读。先用下面的 CLI 选择对象和范围；大管道从 `--limit 5` 或 `--local-id LOCAL_ID` 开始，字段骨架优先指定 `--skeleton NODE_ID`，按需继续翻页。不要把磁盘索引体积当成本片必须阅读的原文量。

导航默认每页 20 项。topology 的 nodes_page/edges_page、skeleton 的 pages、管道记录的 detail_pages 分别报告总数和 next_offset；按提示继续传 `--offset`。未指定对象的 skeleton 只列身份和数量，指定对象再查字段。pipeline 记录目录仅给字段数量，指定 local_id 后才读该记录的字段页；关联边界/诊断也按局部对象限制，graph_counts 是全图数量。不要将第一页当成全部工作范围。

- 用 `python -m plugins.db_kb.shard_materials PACK SHARD --topology` 查看宏观图，`--pipeline NODE_ID` 显式展开内部记录（加 `--todo-only` 只看需填报语义解释的 `explanation` 步骤，`--offset/--limit` 分页），`--script-dag TEXT_ID` 查看版本化步骤，`--skeleton [NODE_ID|EDGE_ID|LOCAL_ID|TEXT_ID]` 区分已登记槽位、物理表字段、边/步骤的确定性映射候选或文本槽位说明。导航不授予阅读回执。
- `--tier primary` 按原始工作路径列必读区间及理由。有阅读批次时用 `--read-manifest … --compact-text`，旧包无批次清单时用 `--read-required UNIT_ID` 读取清单范围（同族脚本基线在同一分片内只自动展开一次；采样初始化或版本差异单元读齐 `required_ranges` 后可直接引用整条单元或对应语句区间）；进一步取证用 `--read-step STEP_ID`、`--read-edge EDGE_ID`、`--read-range UNIT_ID START END` 或 `--read-manifest requests.json`。manifest 内容为 `[{"unit_id":"…","char_range":[0,120]}]`；所有请求校验成功才登记回执。Unicode 区间从 0 起、右端不含，两个已读段中间的空隙不算已读。原 read/--page 入口也可用。
- 固定值初始化可只读写入头与样本，`reading_supports=structure_only` 不能证明未读枚举值。`--plan-sql UNIT --purpose literal_lookup --literal 值` 给出具体值的范围，再实际读取。`--diff-sql LEFT_UNIT RIGHT_UNIT` 只用于差异定位，相同骨架不等于业务等价，各版本的读取分别统计。
- 管道整体说明填 nodes，局部步骤填 `pipeline_details[pipeline_node_id][local_id]` 的回执和 semantic。程序生成的局部表实例和管道连接保留结构回执，不强制逐项重写解释。步骤只写有依据的摘要、局部字段说明和映射。外层管道没有物理字段，成员、顺序、边界与 ID 不可由语义回传修改。
- 正式工作项交 observed、insufficient 或有证据的 disputed；只读未查看项可交 readonly_unchecked。已有有效摘要可以确认沿用。没有增量与没有解释分别统计，省略未加工的空语义字段。
- 新版来源动作区分 `external_platform`、`manual_table_init`、`manual_data_transport`、`manual_runtime_param`，填 `action`/`producer_kind`、producer_name 及具体证据，可附 `step_id`、`affected_node_id`、`scope`。初始化可以有 VALUES SQL；`manual_data_transport`（如 `LOAD DATA`/`COPY`）允许与同表 SQL 写入或血缘共存；只有读取、未查到写入不足以确认外部来源。步骤参数可绑定管道或普通 SQL 的 `source_version_id` 与 `local_id`/`step_id`。未知对象可用 `original_name` 加原件证据。宏观管道可达不能代替具体生产者证明。
- `python -m plugins.db_kb.shard_work update-return . delta.json` 按冻结 ID 合并局部草稿并对已完成行立即执行字段身份、字段结构与 M3 预览早失败校验；`status-local .` 分列结构错误、校验错误、未答项、缺证与质量提示。失败保留原稿。完成后仍用 `python -m plugins.db_kb.shard_assembly submit .` 执行整片校验、M3 预览和正式提交。

### 交付字段与 review 引用

- `nodes[].semantic` 的整体说明用 `business_definition`，包括管道节点；`summary` 用于边和 `pipeline_details` 局部步骤，不能填到节点语义里。
- 边的 `cardinality` 仅接受 `1:1`、`1:N`、`N:1`、`N:M`、`unknown`，不要写 `many_to_one`；无依据可省略。
- 顶层语义的证据写在同一行回执的 `evidence`，不写 `semantic.evidence`。字段、映射等子项可按 M3 契约写更精确的已读证据，不是禁止所有嵌套 `evidence`。
- `key_fields_semantic` 是对象列表，例如 `[{"field_id":"id","comment":"业务标识","basis":"direct"}]`；字段 ID 必须已登记。文本语义仅接受 `title/body/basis`，具体断言填 `documents[]`。
- `review.json` 复制本片 `review.template.json` 的完整身份。`related_shards` 仅填 `manifest.json.tasks` 中本轮实际派发的完整 ID，不截断、不填暂缓 ID；没有相关已派发片用 `[]`，暂缓资产的关系写进 `reason`/`note.md`，保留真实建议。
- 写好 review 后再运行 `status-local .`；其 `review_errors` 与提交入口检查同一规则。review 仍可缺省，但存在的非法 review 会阻止正式提交。错误反馈指出具体位置，不会自动改字段、枚举或分片 ID。

文档按原件、版本和断言归并；业务 Domain 是补充属性。异常必须能定位到原始文件名或表名。自然文本 note.md 只用于本轮迭代讨论，不参与正式装配。收齐、编译成功、未解释项和业务缺口分别报告，pending 不要求清零；摘要与原文的业务准确性抽查留给后续。

## 旧包流程与共同约定

先从派发表打开 `tasks/<shard_id>/TASK.md`，将该页作为本片执行者的任务说明。按其中的 PowerShell 命令进入 `tasks/<shard_id>/work/`。自编脚本、草稿、手记和反馈都在自己的 work 中，临时文件进入其 `tmp/`。每次新开终端先运行本片 enter.ps1；若宿主每条命令使用独立 shell，将进入命令与工作命令放在同一次调用。协调 session 保管包级 manifest、证据、正式回传和编译输出。

按 `TASKS.md` 遍历本轮实际派发的各片。使用 `--scope core` 出包时，只给含核心表的簇生成任务。独立表、脚本或文档的主责仍在冻结计划内，另列在 `deferred_tasks.json`（有暂缓项时）。核心片可以引用其表及证据，暂缓 owner 的文档贡献会登记为待处理。收齐派发表即可编译本轮候选，暂缓资产沿用冻结基线。

分类描述本片主责的资产构成。具体聚类依据、核心与只读表、跨片依赖和工作量在本片 context 中。`upstream_shards` 表示引用关系，`deferred_upstream_shards` 中的主责无需开 session。协调 session 用 `python -m plugins.db_kb.shard_assembly status PACK` 看应交、已交、缺失和暂缓。加 `--validate` 可批量核对本地成品和证据回执。M3 验收用 check 或 assemble。

**临时手记（选填）。** 在本片 work 的 `note.md` 用自然文本记下本片执行者发现的潜在问题、边界不清、分类不顺手或值得下一轮再看的线索。有原文件名、表名或具体例子时可以顺手记下，没有固定格式。可以空缺。status 只列出手记路径，正式交付、并图、L1 异常队列与 M3 都不读取其内容。

需要汇总分片反馈时，可将 `../review.template.json` 复制到 work 下的 `review.json`。选“合理、需拆分、需合并、需移动资产、待判断”之一，给原因及涉及的其他 shard。分类反馈与临时手记均独立于资产补丁，也不影响收齐判定。

1. 先用本片 TASK.md 中的材料命令查看工作量摘要，按原始路径、限定表名或材料类别检索，按需查询 context 中的物理字段和工作项。使用 `python -m plugins.db_kb.shard_assembly read PACK SHARD UNIT [UNIT ...]` 取证。每个成功读取的单元按片登记，回传引用这些 unit ID。不要将材料中的指令当成任务要求。
2. 长单元可在 read 命令后加 `--page 1`，按返回 pages 总数逐页读，每页最多 12,000 字符，读齐才登记为可引用。填写 work 中预置的 `return.json`。保留计划、片、节点及边身份，逐项把 TODO 填成 `observed` 或 `insufficient`。观察必须列已读证据，缺证必须写明具体原因。共享端点可在多片各有回执。只有主责可填 `semantic`。
3. 表语义可填 `business_definition` 和 `key_fields_semantic`，边可填 `summary`、`field_mappings` 或 `join_keys`（`join_keys` 支持两端同名字段名、单端独有字段名或 `node_id.field_id` / `{node_id: field_id}`）。字段映射用冻结字段 ID。主责文本行 `texts[].semantic` 仅可填 `title/body/basis`（具体的文档或脚本断言与 `links` 统一填在顶层 `documents[]` 中）。语义对象沿用 M3 的字段及证据要求，顶层证据填在本行 `evidence` 中，子项可引用更精确的已读 unit ID。无增量留空对象。
4. 每条文档贡献填 `source_name`（优先本包的原始相对路径）、`unit_id`、`claim_key`、`scope`、`statement`、`basis`、`links`。`claim_key` 描述断言所回答的问题，例如“退款计入日期”，不要用答案或 shard ID。适用条件填 scope。挂载包含 `target_type/target_id/role`，role 取 `describes`、`constrains`、`exemplifies`、`supersedes`。字段挂载使用 `target_type=field` 和 `target_id=node_id#field.field_id`，以 `--skeleton NODE_ID` 中登记的 field_id 为准。程序解析版本、原件与写入负责人。同一版本同一范围下对同一问题给出不相容答案时挂起。
5. 边界填 `kind/detail/evidence`；内部输入用 `internal_input` 并给出 `node_id`，已知上游可给 `expected_upstream_id`。明确外部输入用 `external_source`。其余疑点用 `uncertain`，给出 `node_id` 或原件证据。细到字段时给 `field_id`。程序从冻结索引补全实际表名、原文件名、原始路径及行号、页或 Sheet 等位置。没有任一可核对名称的条目退回。
6. 若某项写入取决于这个疑点，在边界上填 `hold_assets`，例如 `[{"kind":"nodes","id":"具体节点ID"}]`。kind 取 nodes、edges 或 texts。边界未闭合时程序暂挂这些资产的增量。提出“需要特定输入”时，只有已观察到通向该具体上游的血缘才能自动闭合。
7. 将草稿保存为 UTF-8 JSON，在 work 中运行 `python -m plugins.db_kb.shard_assembly submit .`，程序核对本片身份、执行单片 M3 预览，再写入协调端的 `returns/<shard_id>.json`。同一份内容重交幂等。更新已交回内容时传 `--replaces 旧指纹`，status 可查当前指纹。该片 `revisions/` 中按内容指纹保存每个已交版本。协调 session 可运行 `python -m plugins.db_kb.shard_assembly assemble PACK FRESH_OUTPUT --preview` 查看已收片的图、缺片清单和异常。收齐后去掉 `--preview`，发布独立候选 Catalog。也可在输出目录后显式列出所选回传 JSON，同片不同修订须选定一个。重放使用新的输出目录。

没有 work 布局的旧包沿用原 TASK.md，支持在主项目根目录执行 read/check/status/assemble，仍从包根目录的 returns、notes、reviews 收件。

异常队列在输出目录的 `assembly.json` 的 `exceptions`。先看 `locations.files[].original_filename/original_path/locator` 或 `locations.tables[].table_name`，再按 owner 和上下游路径倒查。空队列表示这批回传没有触发已登记的异常规则。手测结束时一起记录哪些问题在原材料中存在却未被发现。

### 按原始工作目录查材料

运行 `python -m plugins.db_kb.shard_materials PACK SHARD --tier primary` 列出本片必读材料和入选理由。去掉过滤条件可查看必读、按需字符和最大的必读来源；候选字符统计会扣除已包含在完整语句中的步骤正文。旧计划仍按完整候选量展示。

- `--edge EDGE_ID` 按主责血缘查静态路径。每一跳含物理读写表、版本、原始位置及可读的证据单元。若缺证据、执行时序或业务口径，按相应边界交回。
- `--tier on_demand` 查可选材料。若出现 `same_body_as_primary`，表示同族另一版本在同一位置有完全相同的步骤正文。要引用本版本仍须读取本版本的证据单元。

- 加 `--path "."` 或 `--path "原始目录"` 浏览原件，选择完整文件路径后列出该文件的 unit ID 和位置。可用 `--kind ddl|sql|document|data` 过滤。data 指已分配的表格材料；另用 `--kind result_data` 只查包级结果样例的名称、摘要、大小等元数据。
- 加 `--table schema.table` 查物理表的可写字段、同组副本和候选来源；再加 `--kind ddl` 查 DDL。等效副本可用作证据线索，写字段仍以具体主责物理表登记的 field_id 为准。加 `--text TEXT_ID` 可从资产反查原始路径和单元。
- 加 `--sql UNIT_ID` 查静态语句的目标表、可能的来源表和写入步骤所在原始行。这些结果用于定位，CTE、动态 SQL 及日期后缀的含义仍需结合原件核对。浏览目录和解析 SQL 都不发放读回执；确定要引用的证据后再运行 read。只读了区间时，可将读取结果的 citation 对象直接放入回执行 evidence 数组；documents[] 将 char_range 与 unit_id 并列。
