# 前端分件

- `app/`：React / TypeScript / Vite 源码、单元测试及 `package-lock.json`。
- `static/`：当前预构建文件，装配后由宿主在 `runtime/web/static/` 托管。

普通运行只需 Python 环境，打开宿主显示的本地地址即可。默认 `/` 为传统输入式 Agent 工作台，`/#/atlas` 为知识图谱大屏。

修改前端时，使用 Node v24.15.0 / npm 11.12.1 基线，在装配后的 `runtime/web/app/` 运行：

```powershell
npm ci
npm test
npm run dev
```

开发页面为 `http://127.0.0.1:5173/static/`，API 代理到宿主 `http://127.0.0.1:8093`。`npm run build` 输出运行副本的 `web/app/dist/`；`npm run publish:local` 直接更新运行副本的 `web/static/`。交付包中的源码与静态分件保留用于核对基线。

`app/README.md` 保留原工程说明，其仓库相对路径适用于原结构；本交付包的组件位置与启动步骤以本文件及 `../docs/USAGE.md` 为准。审阅与互动式界面的后续设计范围见交付说明。
