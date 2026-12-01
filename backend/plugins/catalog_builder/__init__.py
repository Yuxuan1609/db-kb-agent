"""Catalog preparation and phase tools, shared by L1 and standard custom_subagent."""
from core.plugin_registry import PluginSpec, register_plugin
from . import service


def _schema(name, description, properties, required):
    return {"type": "function", "function": {"name": name, "description": description,
        "parameters": {"type": "object", "properties": properties, "required": required,
                       "additionalProperties": False}}}


BUILDER_SCHEMA = _schema("catalog_builder",
    "Pre-shard only: preprocess raw local materials, classify shards and create the original task pack. "
    "Returns only execution status and receipt_path. Read that receipt for task/report paths. "
    "Launches no agents; L1 owns dispatch and review.",
    {"source_dir": {"type": "string"}, "workspace_dir": {"type": "string", "description": "Optional fresh absolute output directory"},
     "execution_profile": {"type": "object", "additionalProperties": False, "properties": {
         "context_tokens": {"type": "integer", "minimum": 1024}, "supports_subagents": {"type": "boolean"},
         "target_fraction": {"type": "number", "exclusiveMinimum": 0, "exclusiveMaximum": 1},
         "max_fraction": {"type": "number", "exclusiveMinimum": 0, "exclusiveMaximum": 1}}},
     "catalog_id": {"type": "string"}, "preparation_profile": {"type": "string"},
     "mode": {"type": "string", "enum": ["create", "append"], "description": "Append processes only incoming material. For a small, self-contained shard L1 performs the M3 work itself. Delegate when the workload warrants it."},
     "catalog_root": {"type": "string", "description": "Append target, defaults to the active Catalog"},
     "related_node_ids": {"type": "array", "items": {"type": "string"}, "uniqueItems": True,
                          "description": "Append only: existing tables to include when interpreting new documents"},
     "max_local_tasks": {"type": "integer", "minimum": 1,
                         "description": "Append only: cap the number of local tasks for a larger batch; default 1"},
     "catalog_title": {"type": "string", "minLength": 1, "description": "Display title; default is the materials folder name plus 知识库. Frozen before the processing plan is created."},
     "clustering_algorithm": {"type": "string"}, "clustering_parameters": {"type": "object"},
     "dispatch_rounds": {"type": "integer", "minimum": 1, "description": "Recommended dispatch waves; default 2"},
     "batch_size": {"type": "integer", "minimum": 1, "description": "Optional batch size overriding dispatch_rounds; no agents are launched"},
     "load_guidance": {"type": "boolean", "description": "Enable the host session workflow snippet; default true"}}, ["source_dir"])
FINALIZE_SCHEMA = _schema("catalog_finalize",
    "Inspect shard review/note diagnostics or execute ONE post-shard phase explicitly selected by L1. "
    "Returns only execution status and receipt_path; read the receipt and required report paths before proceeding. "
    "Append supports inspect, assemble and publish only. inspect reads artifacts, not background job status. Other actions never auto-advance; "
    "L1 reviews reports and known issues before choosing the next action. synthesize uses the existing Post-Shard algorithm.",
    {"workspace_dir": {"type": "string"},
     "action": {"type": "string", "enum": ["inspect", "assemble", "synthesize", "apply", "migrate", "publish"]},
     "domain_id": {"type": "string", "description": "Append assemble only: assign newly added assets to this existing business domain"},
     "shard_ids": {"type": "array", "items": {"type": "string"}, "uniqueItems": True},
     "offset": {"type": "integer", "minimum": 0}, "limit": {"type": "integer", "minimum": 1, "maximum": 25},
     "post_shard_route": {"type": "string", "enum": ["direct", "hybrid"]},
     "workers": {"type": "integer", "minimum": 1}, "role": {"type": "string"},
     "catalog_root": {"type": "string", "description": "Fresh publication target; publish only"}}, ["workspace_dir", "action"])

TOOLS = (("catalog_builder", BUILDER_SCHEMA, service.catalog_builder),
         ("catalog_finalize", FINALIZE_SCHEMA, service.catalog_finalize))


def mount_tools(main_registry, sub_registry):
    for registry in (main_registry, sub_registry):
        if registry is not None:
            for name, schema, handler in TOOLS:
                registry.register(name, schema, handler, toolset="catalog_builder", override=True, validate_args=True)
    return [name for name, _, _ in TOOLS]


def prompt_context(session_id=""):
    return ("[Catalog 生成插件 (catalog_builder)]\n"
            "部署设置或回执标明 supports_subagents=false 时，先向用户列出 TODO，再由你按 TODO.md 逐项读取、保存草稿和提交；不要派子代理。"
            "立即展示 material_warning；发布暂停时由用户在独立问答中批准，普通聊天不能代为审批。"
            "追加时，材料和目标路径已明确就先调用 catalog_builder(mode=append, source_dir=材料原路径, catalog_root=目标路径)。准备阶段已扫描输入并校验目标，按回执定位所需文件即可。单片且材料简单时，你直接在本片工作目录阅读证据、提交 M3 回传，依次 inspect、assemble、publish。仅在本轮允许并行且有委派工具时分工。"
            "材料建库先用 catalog_builder：只做原预处理/分类/任务包，不启动代理。"
            "主代理串行时亲自完成和修订每片。允许子代理并行时可通过 custom_subagent 分工并收取完整报告，委派默认用 catalog_generation role，用户指定本轮role时以用户为准。"
            "工作流片段按需由宿主 snippet 机制加载。catalog_finalize 每次只执行你选择的一个后段动作。"
            "两个工具只返回执行状态与receipt_path；先读取小回执，再按路径读取必要诊断，不整包展开Catalog。"
            "M3通过不等于语义验收；先审阅报告里的已知问题，再决定继续、修订或询问用户。")


def setup_plugin():
    register_plugin(PluginSpec(name="catalog_builder", description="Material preparation and L1-controlled Catalog phases",
                              mount_tools=mount_tools, prompt_hook=prompt_context))
