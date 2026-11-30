# `plugins/db_kb/doc_parser` — 文档与多模态物理证据解析器（Fork 基线）

本目录从 `D:\skillproject\wg6-financial-standard-review\parser` 完整 Fork 迁入，作为 DB-KB Agent **阶段 2（真实材料加工 Pipeline `Stage 1A / 1B`）** 的文档解析参考底座。

## 模块职责概览

| 文件 | 原始职责与可复用能力 |
| --- | --- |
| [`parse_entry.py`](parse_entry.py) | 统一无交互解析入口 `parse_document(path, ocr_mode="off"\|"auto"\|"force")`，输出带 `integrity` 诊断的 `document_evidence` |
| [`docx_parse.py`](docx_parse.py) | OOXML `.docx` 深度解析：正文、页眉页脚、脚注尾注、文本框 (`w:txbxContent`)、公式 (`m:oMath`)、修订状态接受 (`w:ins`/`w:del`)、表格单元格坐标 (`table_index/row_index/cell_index`) 及图形占位块 (`w:drawing`) |
| [`numbering.py`](numbering.py) | Word 自动编号 (`word/numbering.xml` + `styles.xml` 继承链) 确定性恢复 |
| [`ooxml_text.py`](ooxml_text.py) | OOXML Run 级可见文本提取、域指令 (`w:instrText`) 与 XPath `body_path` 定位 |
| [`pdf_parse.py`](pdf_parse.py) | 基于 `pypdf` 文本矩阵 (`Tm × CTM`) 的 PDF 文字层提取、行聚类 (`group_lines`) 与用户空间 `bbox` 计算 |
| [`ocr_plugin.py`](ocr_plugin.py) | 可插拔 OCR 适配层（默认支持百度 OCR + `pdftoppm`/`pypdfium2` 页面渲染，凭证通过环境变量或 `OCR.txt` 读取） |
| [`semantic_view.py`](semantic_view.py) | 第二层确定性语义切块参考实现（从 `document_evidence` 组装编号章节、引导段父子列项、表格与索引） |
| [`verify_locator.py`](verify_locator.py) | 物理证据锚点回查校验器（确保所有 `locator` 在原文档中可复核） |
| [`common.py`](common.py) | `document_evidence` 标准数据结构、SHA256 计算、`locator_docx` / `locator_pdf` 与完整性诊断规则 |

> **后续演进说明**：阶段 2 实施时将基于本目录适配数据库交接文档中的**数据字典表识别、内嵌图片 OCR 补读及章节口径切块**，并收敛至 [阶段1交付与资产契约](../../../docs/design/knowledge_delivery_v1.md) 定义的 **4 大标准区块字段契约**。
