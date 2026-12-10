# M2-01 Document Intelligence Test Corpus

本目录是 **合成企业文档**。`expected/F01.json` 至 `F07.json` 描述逻辑上的正确文档结构，不是 `CanonicalDocument` 设计，也不按当前 Parser 的 `segments` 字段组织。旧 Parser 的行为仅作为独立基线记录在本页与执行报告中。

## 内容与定位

| ID | 源文件 | 结构重点 |
| --- | --- | --- |
| F01 | `source/F01_policy_multipage.pdf` | 2 页；H1/H2/H3、正文、有序/无序列表、章和页边界 |
| F02 | `source/F02_continued_table.pdf` | 2 页连续表格；重复表头；第 1–6 行连续，第 6 行 `MAT-206` |
| F03 | `source/F03_structured.docx` | 三级标题、正文、编号列表、页眉页脚；无表格 |
| F04 | `source/F04_merged_table.docx` | 表格前后正文；表头与数据行；横向与纵向合并；正文/表格顺序 |
| F05 | `source/F05_inventory.xlsx` | `Stock` 与 `Reservations` 两个 Sheet；数值、空单元格、合并标题 |
| F06 | `source/F06_purchasing.csv` | UTF-8 中文采购数据；SKU、物料编码、数量、单价 |
| F07 | `source/F07_guide.md`、`source/F07_notes.txt` | Markdown 标题、列表、代码块、长段落、特殊符号；独立 TXT |

`expected/` 每组一份。共同字段为 `fixture_id`、`source_files`、`elements`、`expected_reading_order`、`structure_boundaries`、`location_tolerance`、`key_text_assertions`；特定格式另有 `tables`、`sheets`、合并范围等。`elements[].location` 记录逻辑证据位置。DOCX 未固定渲染分页，因此 Expected 只断言正文顺序，不推断页码。F04 合并坐标为从 1 开始的表格行列，F02 页码和表格行号均要求精确。

`questions/questions.json` 有 10 条问题。每条包含 `question`、`expected_answer`、`fixture_id`、`expected_evidence_location`，并额外给出稳定 `question_id`。定位指向 Expected 元素和具体源文件；适用时还包括页、Sheet、行或列。`manifest.json` 记录 16 个语料文件的大小与 SHA-256，不含脚本、说明和报告。

## 生成与校验

使用项目现有 `.venv`，不安装依赖；要求其中已有 `python-docx`、`openpyxl`、`pypdf`。从项目根目录执行：

```powershell
& .\.venv\Scripts\python.exe -B tests/fixtures/document_intelligence/generate.py --output <全新空目录>
& .\.venv\Scripts\python.exe -B tests/fixtures/document_intelligence/validate.py --root <该目录>
& .\.venv\Scripts\python.exe -B tests/fixtures/document_intelligence/validate.py --legacy-baseline
```

生成脚本先检查全部目标文件，再以独占新建模式写入；任何目标文件已存在时直接拒绝，不覆盖。校验脚本只读：检查清单哈希/大小、在内存中重生成并逐字节比较，打开各格式验证内容与结构，核对问题到证据的映射。`--legacy-baseline` 另在本机对当前 Parser 做隔离观察。没有 MySQL、Qdrant、Ollama 或模型调用。

PDF 使用 Python 标准库写入可提取的 PDF 1.4 文本对象，避免新增生成依赖；由于采用 PDF 内置 Helvetica，PDF 原文为英文 ASCII。中文问题映射到其英文证据。F02 表格有真实的线框和两页重复表头；结构语义在 Expected 中明确。`pypdf` 用于打开并核验 PDF。OCR 不属于本阶段验证范围。

## 旧 Parser 基线与 Expected 的边界

当前旧 Parser 对 F01/F02 主要按整页抽取文本，不恢复标题、列表或跨页续表结构；对 F03 返回段落，不保留页眉页脚和标题级别；对 F04 因表格存在而拒绝；F05/F06 在上传白名单阶段就拒绝，若直接交给 Parser 也失败；F07 按空行分段，不理解 Markdown 结构。这些是 **旧实现的观察**，不是 Expected 的标准答案。实际本机运行结果见 `M2-01_execution_report.md`。
