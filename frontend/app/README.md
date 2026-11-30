# DB-KB 工作台前端

React + TypeScript + Vite；默认根路径 `/`（及 `#/chat/*`、`#/ops`）提供对齐父项目的三栏可拖拽会话式 IDE 工作台（左侧会话管理、中部对话与 `/` 命令补全/一键折叠思考与工具/显著实时 Token 用量计数器、右侧任务/只读知识资产速览/异步池/诊断四个工作面板页签及设置与独立问答弹窗；`审阅` 界面留待第二大阶段统筹接入），`#/atlas*` 提供独立全宽知识拓扑大屏（Topology Studio），共用全局 Catalog 与会话，业务事实来自插件的只读投影。宏观阶段与验收记录见 [施工底稿](../../docs/engineering/frontend_implementation_plan_v1.md)。

## 开发与构建

在本目录执行：

```powershell
npm ci
npm run dev
npm test
npm run build
```

开发服务为 `http://127.0.0.1:5173/static/`，`/api` 代理至 `http://127.0.0.1:8093`。可在仓库根目录以 `python scripts/web_app.py --port 8093` 启动正常后端；不要在无意调用模型时发送消息或测试模型。

`npm run build` 生成本目录 `dist/`。完成验收后执行 `npm run publish:local`，将构建输出写入并替换 `web/static/`。现有 FastAPI 根路径直接托管该产物，运行时无需 Node。源码与 lockfile、当前静态产物一起保存；更新源码后需重新构建。

## 验证

`npm test` 检查图形布局、引用、消息流、审阅与全局状态。Python 回归仍在仓库根运行 `python -m pytest tests/ -q`。

```powershell
npx playwright install chromium
npm run test:e2e
```

浏览器测试默认访问 Vite；`FRONTEND_URL` 可指定已构建的 FastAPI 页面。`workbench.spec.ts` 需要一个可用真实 Catalog，使用独立测试后端和会话目录运行；`synthetic.spec.ts` 拦截资产请求验证合成图。浏览器测试不发送真实模型问题。截图保存在仓库的 `runs/frontend_v1/`，临时运行记录不提交。

## 接口与状态

- `api/http.ts` 统一错误、请求与查询串；`/view/*` 复用五读和高阶搜索契约。
- 图的显示选择完全由后端决定；前端几何布局、筛选和缩放不改变业务语义。
- Catalog 是全局上下文。目录选择使用物理根路径消除同 ID 的不同交付目录歧义；切换明确确认，指纹变化废弃旧选择和问题预览。
- 传统工作面板的资产搜索复用 `POST /view/search` v2 契约和原样续查参数，显示结果分页及检索不完整状态。Catalog ID、物理根目录或指纹变化会清理旧搜索和速览、取消旧请求；未发送的对话草稿继续保留。空会话不显示 Token 用量，创建或选择会话后显示该会话用量。
- 资产引用贯穿地图、选择托盘、发问和回答导航；问答仍通过既有宿主 API。
- 新交互开发须同步契约或施工记录，并覆盖分页、异步竞态、空态及证据不足情况。
