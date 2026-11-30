"""Planned ablations, with explicit contrasts and controls; no algorithm choice."""
from .contracts import fingerprint
from .features import project_features, validate_feature_set


def build_matrix(case, features):
    validate_feature_set(features, case)
    definitions = [
        ("A", ["S"], "direct", "结构参照", None),
        ("B", ["S", "D"], "direct", "数据库侧语义的增量", "A"),
        ("C", ["S", "T"], "direct", "自然文本语义的增量", "A"),
        ("D", ["S", "D", "T"], "direct", "数据库与自然文本的互补作用", ["B", "C"]),
        ("E", ["S", "D", "T", "P"], "direct", "显式目录及文件名的增量", "D"),
        ("F", ["S", "D", "T", "P"], "coarse_domain", "粗 Domain 中间组织的增量", "E"),
    ]
    trials = []
    for trial_id, channels, fusion, question, contrast in definitions:
        projection = project_features(features, channels)
        trials.append({"trial_id": trial_id, "channels": channels, "fusion": fusion,
                       "projection_id": projection["projection_id"], "question": question,
                       "contrast_with": contrast, "status": "planned",
                       "embedding": "disabled" if channels == ["S"] else "shared_model_pending",
                       "profile_count": len(projection["business_profiles"])})
    matrix = {"schema_version": "clustering-matrix-1", "case_id": case["case_id"],
              "feature_set_id": features["feature_set_id"], "status": "design_only",
              "reference": {"id": "legacy", "cluster_count": len(case["baseline"]["clusters"]),
                            "role": "historical_reference_not_pure_sql_ablation"},
              "trials": trials,
              "controls": {"algorithm_id": None, "algorithm_version": None, "embedding_identity": None,
                           "parameters": None, "execution_budget": None, "search_budget": None,
                           "seed_schedule": [0, 1, 2, 3, 4],
                           "fixed_preprocessing": features["preprocessing"],
                           "routing_policy": "freeze_common_policy_for_membership_comparison",
                           "normalization": "freeze_per_channel_scaling_no_implicit_renormalization_after_ablation",
                           "calibration_policy": "pilot_cards_are_development_only_never_holdout",
                           "holdout_policy": "later_review_unseen_scenarios_no_unique_partition_labels_required",
                           "holdout_pack_id": None},
              "followups": [
                  "Compare algorithms with fixed features and equal tuning budgets after feature screening.",
                  "Remove embeddings while retaining deterministic D/T/P features.",
                  "Shuffle semantic-to-object assignments, preserving object kind and reporting changes in size/cost.",
                  "Test input order and nearby parameters; use repeated seeds only for stochastic algorithms.",
                  "Compare at similar workload/granularity as well as natural cluster counts.",
                  "Verify scoring rejects the single-cluster and all-singleton extremes."],
              "interaction": "Compare (D-C) against (B-A) on each predeclared metric; no invented aggregate score.",
              "readiness": "Fix inputs and parameters for exploration; quality scoring awaits discussion of the first results."}
    matrix["matrix_id"] = "matrix_" + fingerprint(matrix)
    return matrix


def render_matrix(matrix):
    lines = ["# 聚类实验矩阵", "", "状态：仅配置设计，尚未运行新算法或真实 Embedding。",
             "", f"材料：`{matrix['case_id']}`", f"特征：`{matrix['feature_set_id']}`", "",
             "旧基线含目录与名称信息，单列为历史参照。A–D 为数据库语义／自然文本的 2×2 对照。", "",
             "| 组别 | 特征 | 组织方式 | 比较问题 | 对照 |", "| --- | --- | --- | --- | --- |"]
    for trial in matrix["trials"]:
        lines.append(f"| {trial['trial_id']} | {' + '.join(trial['channels'])} | {trial['fusion']} | {trial['question']} | {trial['contrast_with'] or '—'} |")
    lines += ["", "S：SQL 结构；D：数据库名称／字段／SQL 正文代理词；T：文档正文与 Sheet 标题；P：目录和文件名。",
              "", "E/F 的特征投影完全相同，仅比较直接关联与粗 Domain 中间组织。", "",
              "固定条件：材料与解析、脚本族划分、算法及版本、模型及修订、各通道尺度、共同路由策略、执行预算。",
              "先固定参数消融；需要比较各方法最佳效果时另开等调参预算实验。簇数和实际成本同时报告。", "",
              "当前未选择算法、模型或预算，尚未建立封存验收集。试评卡只用于校准标准，不作为盲测答案。",
              "关闭 P 只移除显式路径输入；既有脚本族划分仍是各组共同的预处理条件。正文自然提到路径的内容保留，并不承诺消除所有相关信息。",
              "", "后续对照：Embedding 开关、算法替换、语义对应关系打乱、参数及顺序扰动；先筛选后开展。"]
    return "\n".join(lines) + "\n"
