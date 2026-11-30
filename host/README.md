# 通用 Agent 宿主

`core/` 与 `capability/` 提供单层 L1 主控、标准 custom_subagent、工具注册、会话与任务持久化、上下文管理及 HTTP/SSE 服务；`prompts/` 保存基础提示词，`config/` 保存通用工具设置。

宿主通过 `core/plugin_registry.py` 加载业务插件，工具按既有约定挂载到主控与子代理。HTTP 服务由宿主统一启动，业务插件向同一服务挂载自己的路由。

本目录是交付分件；请从包根运行 `tools/assemble.py`，再用 `tools/start.py` 启动统一运行目录。直接在此目录运行会缺少已装配的业务插件、配置及前端静态文件。

依赖位于本目录 `requirements.txt`；普通用户从包根安装总 `requirements.txt` 即可。具体运行、环境变量和会话 home 设置见 `../docs/USAGE.md`。
