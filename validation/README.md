# 本次交付验证

在全新 Python 3.13.14 虚拟环境安装完整传递依赖锁，pip check 通过。

- 后端离线回归：**994 passed**，1 条上游 Starlette/httpx 弃用提示。
- 前端：**49 passed**，TypeScript/Vite 构建通过，产物与提交中的静态前端逐字节一致。
- 两个 Demo：可加载、可切换、派生页一致；主控与子代理业务插件挂载、API、根页面与静态资源通过自检。
- 原宿主真实进程以现有 dump 替身模式启动，结算 Demo ready，页面返回 200；验证后已停止。
- 源工作区 Git 仍干净；凭据扫描无现有密钥字面量；只有两个 Demo manifest。

测试仅在独立装配目录执行，没有真实 LLM 调用或 SQL 执行。前端测试包含已有 React act 提示，不影响通过。

去掉原配置内嵌密钥后，首次直接运行 pytest 有一项构造 SDK 客户端的测试因空凭据失败，未发送网络请求。交付提供的 run_tests.py 仅在测试子进程注入无效占位密钥，完整复跑 994 项通过，测试源码和产品源码不变。使用说明以该入口为准。

详细报告：summary.json、clean-env-smoke.json、delivery-checks.json、demo-format-changes.json；原始测试输出为 backend-pytest.log、frontend-vitest.log、frontend-build.log。源文件映射在 source-map.json。结算库现有材料原件缺失、未带 JSON schema helper 资源等边界见 ../docs/DELIVERY.md。
