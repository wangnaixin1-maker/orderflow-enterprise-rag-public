# OrderFlow Enterprise RAG — M2-01 执行报告

日期：2026-11-17。范围：合成 Document Intelligence Test Corpus、逻辑结构 Expected、问题、清单、生成与本地校验；未进入 M2-02。

## Git 保护与新增文件

- 开始时 `master`，HEAD `ae5a8ffb38aec88e4993c1d3de14f96e7fc6da00`；`git status --short` 为 **216** 个状态条目（82 暂存变化、76 未暂存变化、131 未跟踪条目；分类有重叠）。之前阻挡路径的零字节普通文件 `tests` 已由负责人处理为目录。开始时 `tests/fixtures/document_intelligence/` 不存在。
- 仅在此前不存在的 `tests/fixtures/document_intelligence/` 内新增文件。没有 `git reset`、`git clean`、切分支、`git add`、`git commit`，没有覆盖任何既存文件。生成器使用独占新建 `xb`，并在写入前检查目标冲突。
- 最终 `git status --short` 为 **217** 个状态条目（82 暂存变化、76 未暂存变化、132 未跟踪条目）。顶层增加的唯一状态条目是 `?? tests/fixtures/document_intelligence/`；其内部 21 个新文件如下。其他原有状态未由本任务改变。

| 新增文件 | 作用 |
| --- | --- |
| `source/F01_policy_multipage.pdf` | 2 页库存和订单制度；H1/H2/H3、段落、两种列表、页码 |
| `source/F02_continued_table.pdf` | 2 页采购表；重复表头、6 行连续数据及页码 |
| `source/F03_structured.docx` | 无表格 DOCX；三级标题、段落、编号列表、页眉页脚 |
| `source/F04_merged_table.docx` | 巡检表 DOCX；表前/表后段落、横向与纵向合并 |
| `source/F05_inventory.xlsx` | `Stock` 和 `Reservations`；数值、空值、合并单元格 |
| `source/F06_purchasing.csv` | 中文 UTF-8 采购行、SKU、物料编码、数量和单价 |
| `source/F07_guide.md` | 标题、列表、代码块、特殊符号及超过 800 字符的长段落 |
| `source/F07_notes.txt` | 独立纯文本巡检说明 |
| `expected/F01.json` | 多页制度的标题级别、段落、列表、页/章边界与顺序 |
| `expected/F02.json` | 跨页表的重复表头、续表关联、表头到数据行映射 |
| `expected/F03.json` | DOCX 标题、列表、正文、页眉页脚与正文顺序 |
| `expected/F04.json` | DOCX 表格行列、表头、合并范围及段落/表格顺序 |
| `expected/F05.json` | Sheet 顺序、表头、数值、空单元格及合并范围 |
| `expected/F06.json` | CSV 表头、中文数据与列值对应关系 |
| `expected/F07.json` | Markdown/TXT 双文件的结构与文本位置 |
| `questions/questions.json` | 10 个问题、预期答案及具体证据位置 |
| `manifest.json` | 16 个语料文件的路径、字节数与 SHA-256 |
| `generate.py` | 只创建新文件的可重复生成器；拒绝覆盖 |
| `validate.py` | 纯本地只读内容/结构/哈希/问题核验及可选旧 Parser 基线 |
| `README.md` | 目录使用方式、Expected 契约与旧 Parser 基线边界 |
| `M2-01_execution_report.md` | 本执行记录 |

## Fixture 实际内容与 Expected 完整性

| ID | 实际内容与关键结构 | Expected 核验位置与边界 |
| --- | --- | --- |
| F01 | 第 1 页规定 `CONFIRMED` 后预留库存；第 2 页规定 `CANCELED` 后释放 reserved quantity。含三级标题、编号/无序列表。 | 精确页码、逐元素阅读顺序、第二章边界。 |
| F02 | 第 1 页第 1–3 行，第 2 页第 4–6 行；两页均有 `Line / SKU / Material code / Quantity` 表头；末行物料编码 `MAT-206`。 | 同一表的续表关系、重复表头、连续行号、每列与数据行的对应关系，页/行误差 0。 |
| F03 | `Equipment Inspection Standard`；泵 P-01 早班前巡检；两个编号步骤；第二章升级处理；页眉页脚。 | H1/H2/H3、正文顺序、编号列表、独立页眉/页脚；不声称 DOCX 固定页码。 |
| F04 | `Inspection Findings`；表前说明、5 行 4 列表格、表后修复要求；标题行 A1:D1 横向合并，`North wing` 在 A3:A4 纵向合并。 | 表头与 3 条数据行逐列对应，两个合并范围及正文/表格顺序。 |
| F05 | `Stock`：LAB-A-001 在库 120、`D3`/`D5` 为空；`Reservations`：LAB-A-001 在 `CONFIRMED` 状态预留 12；两 Sheet 各有合并标题。 | Sheet、表头、数值类型、空值、合并范围和行号。 |
| F06 | 3 条中文采购行；LAB-A-001 / MAT-101 / 数量 12 / 单价 `12.50` / `轴承采购`。 | UTF-8 表头、每列与行值对应关系，行误差 0。 |
| F07 | Markdown 采购与巡检说明、代码条件 `CONFIRMED`、长段落与特殊字符；TXT 独立记载 P-01 早班前巡检。 | 双文件各自的文本顺序、标题/列表/代码块边界；长段落阈值大于 800 字符。 |

七份 Expected 均含 `fixture_id`、源文件、逻辑元素、阅读顺序、关键文本断言、结构边界和定位误差；格式专属的表格、合并范围、Sheet 另行列出。它们**不采用当前 Parser 的输出结构**，也没有冻结最终 Canonical Document Schema。DOCX 未渲染为固定页，因此页码标记 `not_asserted`；PDF 页码精确。

10 条问题覆盖七组 Fixture，包含指定的库存预留状态、取消后释放对象、LAB-A-001 单价、规定章节、跨页表末行物料编码；另覆盖设备巡检、合并表状态、工作簿在库数、Markdown 代码与 TXT。每条问题的答案均能在所指 Expected 元素中定位，本地校验再按实际源文件核对该元素。

## 本地校验命令与真实结果

使用现有 `.venv` 的 Python 3.13.15、`python-docx`、`openpyxl`、`pypdf`；未安装依赖。`reportlab` 不在该虚拟环境中。PDF 由生成脚本以标准库直接写 PDF 1.4 文本/线框对象，使用 `pypdf` 打开验证。PDF 文字采用内置 Helvetica 可表示的英文 ASCII，中文问题引用相应英文原文；CSV、Markdown 和 TXT 含中文。

```powershell
& .\.venv\Scripts\python.exe -B tests/fixtures/document_intelligence/generate.py
& .\.venv\Scripts\python.exe -B tests/fixtures/document_intelligence/validate.py --legacy-baseline
```

真实结果：首次生成创建 **17** 个受清单管理的文件（8 源文件、7 Expected、1 questions、1 manifest），退出码 0。校验最终退出码 **0**：16 个被清单列出的文件大小和 SHA-256 正确；跨进程内存重生成逐字节一致；F01–F07 的格式、结构、阅读顺序、表头/数据行、合并及问题证据映射均通过。生成器、校验器、README、报告不计入 manifest。

随后以 `--output` 对系统临时目录中的**全新目录**再次生成，并对该目录运行 `validate.py --root`，全部通过，退出码 **0**；验证后仅清理了该本轮创建的临时目录。生成器遇到现有目标文件会拒绝写入。

首次校验曾发现 `openpyxl` 保存时将 XLSX `modified` 元数据改为当前时间，导致跨进程哈希不同。已在 `generate.py` 中固定为首轮文件中的元数据时间，保留已创建文件不变；其后跨进程重生成与 manifest 完全一致。F04 校验器起初把纵向合并单元格的额外空段落和 `continue` 属性判错；已按实际 OOXML 修正校验断言，未改 Fixture。最终结果以退出码 0 的复验为准。

## 旧 Parser 隔离基线观察

命令 `validate.py --legacy-baseline` 只读取本轮合成文件，调用现有本地 Parser；未连接任何外部服务，未运行 OCR。该观察**不写入** `expected/*.json`。

| ID | 本轮真实运行结果 | 与逻辑 Expected 的差别 |
| --- | --- | --- |
| F01 | `extract_document` 成功，2 个 segment，页码 1/2。 | 每页合为文本，标题级别和列表结构没有单独恢复。 |
| F02 | 成功，2 个 segment，页码 1/2。 | 表格成为逐页文本，未形成跨页续表或行/列关系。 |
| F03 | 成功，8 个 segment。 | 输出正文段落；标题级别、编号语义及页眉页脚不在结果中。 |
| F04 | `extract_docx_file` 明确拒绝“当前 DOCX 提取暂不支持表格”；公开 `extract_document` 返回 `DOCUMENT_PARSE_FAILED`。 | 表格结构与合并关系不能进入旧解析结果。 |
| F05 | 上传文件名校验拒绝 XLSX；直接交给公开 Parser 返回 `DOCUMENT_PARSE_FAILED`。 | 无 XLSX 摄取。 |
| F06 | 上传文件名校验拒绝 CSV；直接交给公开 Parser 返回 `DOCUMENT_PARSE_FAILED`。 | 无 CSV 摄取。 |
| F07 | Markdown 成功 8 个 segment，TXT 成功 3 个 segment。 | 以文本/空行分段，未恢复标题、列表或代码块语义。 |

## 未完成事项与 UNKNOWN

- **未完成：无 M2-01 必需交付缺项。** 未进入 M2-02；未修改 `app/`、Parser、Chunker、索引任务、配置或依赖。
- **UNKNOWN / 本阶段不验证：** PDF 的跨阅读器视觉排版一致性；DOCX 在具体办公软件中的最终分页；OCR 结果；这些 Fixture 在未来 Parser/Canonical Schema 上的实际结构恢复率。当前校验已确认 PDF 能由 `pypdf` 打开并按页提取文本，DOCX/XLSX 能由现有库打开并核对内部结构。
- 《M2 实施交接包》正文未在当前仓库或项目记忆检索结果中找到；本次以用户给出的 M2-01 明细和 M2-00 审计事实实施。交接包若另有约束，需在审阅时补充核对。
- 未连接 MySQL、Qdrant 或 Ollama，未运行真实数据库集成测试。旧 Parser 基线不能替代未来 M2 解析质量验收。

**M2-01 完成标准判断：PASS。** 七组、8 个源文件、7 份 Expected、10 个问题、manifest、README、生成与校验脚本齐备；全部本地校验和全新目录重复生成通过。停在 M2-01，等待负责人审阅。
