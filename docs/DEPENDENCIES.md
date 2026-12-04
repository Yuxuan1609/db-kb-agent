# 依赖与环境说明

## Python

源码声明 Python >=3.11。本次交付基线实际环境为 **Windows x64、Python 3.13.14**，不表示已验证其他系统或所有 Python 版本。宿主终端优先使用 `pwsh`，其次 Windows PowerShell，再回退系统命令解释器；当前交付以 Windows 使用方式说明。

> **Windows 长路径提醒**：若默认未开启系统 `LongPathsEnabled`（260 字符限制），建议将 `workspace_dir` 与运行目录置于较短路径（例如 `D:\work`），或在系统设置/注册表启用 Win32 长路径，运行 pytest 时也可附加 `--basetemp=D:\_pt`。

依赖文件位于交付包根目录：

| 文件 | 安装范围 |
| --- | --- |
| `requirements.txt` | 完整运行依赖，引用 host / backend 的分件清单 |
| `host/requirements.txt` | 宿主、模型客户端及 HTTP 服务直接依赖 |
| `backend/requirements.txt` | 业务解析所需直接依赖 |
| `requirements-dev.txt` | 运行依赖加 pytest |
| `requirements-lock-win-py313.txt` | 当前 Windows / Python 3.13 运行与测试依赖的完整传递版本锁 |
| `requirements-ocr.txt` | 运行依赖加可选 OCR 页面渲染依赖 |
| `requirements-system-info.txt` | 运行依赖加可选 psutil |

普通安装：

```powershell
python -m pip install -r requirements.txt
```

需要复现本次验证环境时，优先使用 Python 3.13 和完整锁：

```powershell
python -m pip install -r requirements-lock-win-py313.txt
```

这些文件列出版本，未附带离线 wheel 仓库。首次安装仍需可访问包源。完整锁针对所记录的平台与环境，不能直接视为其他平台的验证保证。

## 运行直接依赖

| 依赖 | 版本 | 职责 |
| --- | --- | --- |
| openai | 2.41.1 | OpenAI 兼容协议模型客户端 |
| httpx | 0.28.1 | 网络客户端与供应方请求 |
| PyYAML | 6.0.2 | 配置与 Catalog YAML |
| jsonschema | 4.23.0 | 工具及交付契约校验 |
| fastapi | 0.136.3 | 宿主与插件 HTTP 接口 |
| pydantic | 2.13.4 | Web 入参模型 |
| uvicorn | 0.52.3 | ASGI 服务 |
| pyparsing | 3.3.2 | 保留的工程解析依赖 |
| lxml | 6.1.1 | DOCX OOXML 解析 |
| pypdf | 6.21.2 | PDF 文字层与证据定位 |

本包补齐原顶层清单未列出的 `lxml`、`pypdf`，源码保持原样。PDF 解析使用 pypdf 的部分内部接口，升级版本应重新验证。pytest 验证版本为 9.1.1。

## 可选能力

- **OCR**：`pip install -r requirements-ocr.txt`，提供 `pypdfium2==4.30.1`、`Pillow==11.1.0`。页面渲染也可使用外部 `pdftoppm`。在线识别使用百度 OCR，另需 `BAIDU_OCR_API_KEY`、`BAIDU_OCR_SECRET_KEY`，扫描件处理可能触发外部调用；普通 Demo 浏览无需 OCR。
- **系统信息**：`pip install -r requirements-system-info.txt`，增加 `psutil==7.0.0`；缺失时只降级硬件信息展示。
- **本地 embedding**：源码保留可选 `sentence-transformers` 适配器，本包不附模型权重，也不把其重型依赖放入基础安装。当前普通宿主与 Demo 浏览无需它。

## 前端

运行 `frontend/static` 的预构建页面无需 Node。前端开发基线为 **Node v24.15.0 / npm 11.12.1**；依赖以 `frontend/app/package.json` 与 `package-lock.json` 为准，在装配后的 `runtime/web/app` 执行 `npm ci` 安装，保持交付分件不变。

`npm test` 使用 Vitest；`npm run build` 执行 TypeScript 检查与 Vite 构建。Playwright 是可选浏览器测试工具，需另装浏览器；本包未附 Chromium 二进制，也不把前端端到端测试等同于真实 LLM 验收。

精确环境记录见 `../validation/environment.json`。
