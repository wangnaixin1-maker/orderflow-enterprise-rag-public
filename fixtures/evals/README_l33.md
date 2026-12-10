# 第33课固定评测：案例与字段

`l33_cases_20261104.json` 的 expected 在运行前按合成资料和当前工具规则拟定；这是 **AI_ASSISTED 草案**，仍待学生人工确认。每例标明 `case_id`、类别、输入、数据/身份 fixture、预期、依据、证据层级与人工复核状态。文件摘要和执行时源码、模型、资料与版本摘要记入每次运行的 `frozen_manifest.json`。

字段说明：

- `kind=model` 使用真实 `call_model_node` 的第一轮结果；`tool_name`、`sku`、`tool_count` 来自 SDK 工具请求，`has_text` 只判断有无正文。它验证模型选择/参数，不冒称工具或 MCP 已执行，也不自动判断澄清文字含义。
- `kind=service` 使用实际 `execute_ai_tool` 与独立内存 SQLite 合成用户、商品和订单；`outcome`、`query_user_id`、`item_count`、`found`、`stock` 来自本次服务返回或实际异常。它不是模型准确率，也不写共享业务数据。
- `kind=rag` 使用当前真实 `answer_knowledge_question`、授权合成文档及实际检索/模型。`has_sources` 来自实际 sources，`sources_valid` 仅表示来源匹配当前合成版本/索引并通过服务端复查；语义是否充分需人工复核。
- `kind=blocked` 是缺少同权冲突资料的 RAG 情形，保留定义和原因，不伪造成模型结果。每版 `BLOCKED` 项单独列出，不送入 `compare_case_results`。

两版唯一变化：candidate 在各自的系统提示末尾增加同一条“条件不明确时明确不确定、查询遵循既有工具与证据规则”的说明。baseline 沿用当前系统提示。规则案例不调用提示词，因此两版同条件重测，不能把其通过率解读为提示词效果。模型/检索、语料、评分、身份、资源和输出合同冻结；完整的合成原始结果只保留在本机对应运行目录。

`score_case` 只机械比较 expected 中的字段；没有签字、无人工判断的模型回答必须标记 `PENDING`。`compare_case_results` 只对两边均完成、证据层级相同的编号比较；其他案例显式列为排除。调用路线：案例输入 → 当前节点或服务 → 适配器提取实际字段 → 学生的 `score_case` → 学生的 `compare_case_results` → 报告/人工复核。
