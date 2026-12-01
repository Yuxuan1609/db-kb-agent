# 向已发布 Catalog 追加材料

由宿主 L1 主持。在当前 Catalog 查询本批材料所提的已有资产。对照文档中的业务名称，必要时把已确认相关的物理表身份放进 related_node_ids，让本批文档任务可以引用它们。调用 catalog_builder(mode="append", source_dir=..., catalog_root=...)，source_dir 可以指向单个文件或一个材料目录。

读小回执指向的本次结果。unchanged 表示这些内容和出现位置已经登记，此时结束。prepared 的 prompt_files 列出本批任务。主代理串行时展示 TODO，按本片阅读清单逐批保存草稿，自行提交并核验。允许子代理并行时，小批次优先自己处理，独立分片可用 custom_subagent 分工，每片一个执行者。matched_nodes.json 记录新节点和已对齐的节点。previous_versions_by_path 用于复核同路径材料之间的差异。相同路径本身不足以证明新版已经在生产生效。

只增加出现位置的批次直接 assemble。其他批次先用 inspect 核实回传，再 assemble。读取 append_change.json、其指向的原 assembly/M3 报告和必要的来源定位。核对变化的字段、旧结论以及相关业务域。对有冲突的回传修订后重新 assemble，再 publish。publish 将整个批次提交到准备时选定的 Catalog。锁冲突按已有提案界面确认。基线过期时从更新后的目标重新准备。返回状态和回执路径，按需读取报告。

批次的材料较多时可在准备阶段指定 max_local_tasks。已有业务域适用于本批全部新增资产时，assemble 可传 domain_id。针对新版材料，在 prior_evidence.json 查找旧来源支持的资产，并结合原文复核其适用范围。
