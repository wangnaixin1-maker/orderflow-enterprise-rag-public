"""Offline M2-06 evaluation on the frozen M2-01 fixtures."""

from __future__ import annotations

import argparse
import json
import math
import subprocess
import sys
from collections import Counter, defaultdict
from hashlib import sha256
from pathlib import Path
from statistics import mean, median
from time import perf_counter

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.canonical_schemas import CanonicalDocument, TableBlock
from app.chunk_schemas import ChunkingConfig, TextSlice
from app.chunking import chunk_document
from app.parent_child import ParentChildBatch, build_parent_child
from app.rag_ingest import build_document_chunks
from scripts.compare_document_parsers import FIXTURES, TRIALS

VERSION = "1.0.0"
STRATEGIES = ("recursive", "heading-aware", "table-aware")
LEGACY_BUDGET = 800
LEGACY_OVERLAP = 100
CONFIG = ChunkingConfig()
PAGE_NOISE = {"page_header", "page_footer"}
FROZEN_PARSERS = ROOT / "exports/m2_03_parser_reacceptance"
FROZEN_CHUNKS = ROOT / "exports/m2_04_chunking_reacceptance"
FROZEN_RELATIONS = ROOT / "exports/m2_05_parent_child"


def _read(path):
    return json.loads(path.read_bytes())


def _write(path, data):
    with path.open("x", encoding="utf-8", newline="\n") as stream:
        stream.write(json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False) + "\n")


def _rate(numerator, denominator, *, empty_reason="no eligible units"):
    if not 0 <= numerator <= denominator:
        raise ValueError("invalid rate counts")
    return {
        "status": "MEASURED" if denominator else "NOT_APPLICABLE",
        "numerator": numerator if denominator else None,
        "denominator": denominator,
        "rate": numerator / denominator if denominator else None,
        "reason": None if denominator else empty_reason,
    }


def _not_measured(status, reason):
    return {"status": status, "numerator": None, "denominator": None, "rate": None, "reason": reason}


def _lengths(values):
    if not values:
        return None
    ordered = sorted(values)
    return {"mean": round(mean(ordered), 3), "p50": ordered[math.ceil(0.5 * len(ordered)) - 1],
            "p95": ordered[math.ceil(0.95 * len(ordered)) - 1]}


def _repeat(build):
    runs = []
    reference = build()
    for _ in range(TRIALS):
        start = perf_counter()
        result = build()
        runs.append(perf_counter() - start)
        if result != reference:
            raise ValueError("chunker output changed on repeat")
    return reference, {"seconds": runs, "median_seconds": median(runs), "status": "MEASURED"}


def _required_noise(expected, filename):
    page_markers = [element["text"] for element in expected["elements"]
                    if element["kind"] == "page_marker"
                    and element["location"].get("file", "source/" + filename) == "source/" + filename]
    return [*page_markers, *(expected[key] for key in ("header_text", "footer_text") if key in expected)]


def _physical_noise(values, markers):
    visible_lines = [line.strip() for value in values for line in value.splitlines() if line.strip()]
    if not markers:
        return _not_measured("NOT_APPLICABLE", "fixture has no labeled page noise")
    return _rate(sum(line in markers for line in visible_lines), len(visible_lines))


def _legacy_metrics(chunks, segments, markers):
    text = [chunk["text"] for chunk in chunks]
    located = 0
    for chunk in chunks:
        index = chunk["segment_index"] - 1
        if not 0 <= index < len(segments):
            continue
        segment = segments[index]
        start, end = chunk["start_char"], chunk["end_char"]
        located += (0 <= start < end <= len(segment["text"])
                    and chunk["text"] == segment["text"][start:end]
                    and all(chunk[key] == segment[key] for key in ("page_number", "paragraph_number"))
                    and any(chunk[key] is not None for key in ("page_number", "paragraph_number")))
    absence = _not_measured("NOT_APPLICABLE", "legacy chunk format has no structured field for this metric")
    return {
        "count": len(chunks),
        "length_utf8_bytes": _lengths([len(value.encode("utf-8")) for value in text]),
        "configured_length": _lengths([len(value) for value in text]),
        "budget": {"unit": "unicode_code_points", "limit": LEGACY_BUDGET, "overlap": LEGACY_OVERLAP},
        "over_budget": _rate(sum(len(value) > LEGACY_BUDGET for value in text), len(chunks)),
        "empty": _rate(sum(not value.strip() for value in text), len(chunks)),
        "source_traceable": _rate(located, len(chunks)),
        "heading_context": absence,
        "table_header": absence,
        "parent_child": absence,
        "visible_page_noise": _physical_noise(text, markers),
    }


def _table_row_payload(chunk, block, part):
    data = block.data
    rows = [[("" if data.coverage_status == "complete" else None)] * data.column_count
            for _ in range(part.row_start, part.row_end)]
    for cell in data.cells:
        for row in range(max(part.row_start, cell.row_index), min(part.row_end, cell.row_index + cell.row_span)):
            line = rows[row - part.row_start]
            line[cell.column_index:cell.column_index + cell.col_span] = [cell.display_text] * cell.col_span
    try:
        numbered = [line.split(": ", 1) for line in chunk.text.splitlines()]
        return ([name for name, _ in numbered] == [f"R{row+1}" for row in range(part.row_start, part.row_end)]
                and [json.loads(values) for _, values in numbered] == rows)
    except ValueError:
        return False


def _table_context(block, part):
    data = block.data
    if part.header_status != data.header_status or part.header_columns != data.header_column_indices:
        return False
    headers = set(data.header_row_indices)
    if part.row_role == "header":
        return not part.header_rows and set(range(part.row_start, part.row_end)) <= headers
    preceding = [row for row in data.header_row_indices if row < part.row_start]
    selected = []
    for row in reversed(preceding):
        if selected and row + 1 != selected[-1]:
            break
        selected.append(row)
    return (part.header_rows == list(reversed(selected)) and not any(
            part.row_start <= row < part.row_end for row in headers)
            and (not selected or bool(part.header_source_locator.spans)))


def _matched_f02(document, chunks, expected):
    if expected["fixture_id"] != "F02":
        return _not_measured("NOT_APPLICABLE", "F02-only case")
    wanted = next(item for item in expected["elements"] if item["id"] == "f02-row-6")
    page = wanted["location"]["page"]
    values = wanted["text"].split(" | ")
    tables = {block.block_id: block for block in document.blocks if isinstance(block, TableBlock)}
    for chunk in chunks:
        if chunk.chunk_type != "table":
            continue
        part, = chunk.metadata.source_slices
        if part.block_id not in tables or not _table_row_payload(chunk, tables[part.block_id], part):
            continue
        located = {span.page_number for span in chunk.source_locator.spans if span.kind == "pdf"}
        header_pages = {span.page_number for span in part.header_source_locator.spans if span.kind == "pdf"}
        if (part.row_role == "data" and located == header_pages == {page}
                and any(json.loads(line.split(": ", 1)[1]) == values for line in chunk.text.splitlines())):
            return _rate(1, 1)
    return _rate(0, 1)


def _new_metrics(document, chunks, expected, filename, batch=None):
    blocks = {block.block_id: block for block in document.blocks}
    located = heading_hits = heading_units = header_hits = header_units = 0
    spans_by_precision = Counter(chunk.source_locator.precision for chunk in chunks)
    eligible_tables = {key for key, block in blocks.items() if isinstance(block, TableBlock) and block.text}
    expected_tables = sum(blocks[key].data.row_count for key in eligible_tables)
    table_rows = defaultdict(Counter)
    correct_tables = set()
    header_rows = defaultdict(set)
    covered_text = defaultdict(list)
    text_lengths = {key: len(block.text) for key, block in blocks.items()
                    if block.type not in PAGE_NOISE | {"table"} and block.text.strip()}
    for chunk in chunks:
        slices = chunk.metadata.source_slices
        contributing = [blocks.get(part.block_id) for part in slices]
        if None in contributing:
            continue
        paths = [block.section_path for block in contributing]
        for entry in set(item.heading_block_id for path in paths for item in path):
            heading_units += 1
            heading_hits += any(item.heading_block_id == entry for item in chunk.section_path)
        source_ok = bool(chunk.source_locator.spans)
        if isinstance(slices[0], TextSlice):
            text = []
            valid = True
            for part, block in zip(slices, contributing):
                if part.block_id not in text_lengths or part.end_char > len(block.text):
                    valid = False
                    break
                text.append(block.text[part.start_char:part.end_char])
            source_ok &= {span.model_dump_json() for span in chunk.source_locator.spans} == {
                span.model_dump_json() for source in contributing for span in source.source_locator.spans}
            valid &= "\n\n".join(text) == chunk.text
            if valid:
                for part in slices:
                    covered_text[part.block_id].append((part.start_char, part.end_char))
            located += valid and source_ok
        else:
            part, = slices
            block, = contributing
            if (part.block_id not in eligible_tables or part.row_end > block.data.row_count
                    or part.column_count != block.data.column_count or part.coverage_status != block.data.coverage_status):
                continue
            if block.data.header_status == "identified":
                header_units += 1
            header_ok = _table_context(block, part)
            correct_rows = _table_row_payload(chunk, block, part)
            if not (header_ok and correct_rows):
                continue
            header_hits += block.data.header_status == "identified"
            source_spans = {span.model_dump_json() for cell in block.data.cells
                            if cell.row_index < part.row_end and cell.row_index + cell.row_span > part.row_start
                            and cell.source_locator for span in cell.source_locator.spans}
            fallback = {span.model_dump_json() for span in block.source_locator.spans if span.kind != "pdf"}
            located += source_ok and all(span.model_dump_json() in source_spans | fallback
                                         for span in chunk.source_locator.spans)
            correct_tables.add(part.block_id)
            table_rows[part.block_id].update(range(part.row_start, part.row_end))
            header_rows[part.block_id].update(part.header_rows)
    unique_rows = sum(sum(count == 1 and row not in header_rows[key] for row, count in table_rows[key].items())
                      + sum(table_rows[key][row] <= 1 for row in header_rows[key])
                      for key in correct_tables)
    coverage = 0
    for key, intervals in covered_text.items():
        frontier = 0
        for start, end in sorted(intervals):
            if end > frontier:
                coverage += end - max(frontier, start)
                frontier = end
    parent_links = 0
    if batch is not None:
        batch.validate_against(document)
        parent_links = sum(chunk in batch.children_of(batch.parent_for(chunk.chunk_id).parent_id) for chunk in chunks)
    return {
        "count": len(chunks),
        "length_utf8_bytes": _lengths([len(chunk.text.encode("utf-8")) for chunk in chunks]),
        "configured_length": _lengths([chunk.token_count for chunk in chunks]),
        "budget": {"unit": "ceil_utf8_bytes_div_3_v1", "limit": CONFIG.max_tokens, "overlap": CONFIG.overlap_tokens},
        "over_budget": _rate(sum(chunk.token_count > CONFIG.max_tokens for chunk in chunks), len(chunks)),
        "empty": _rate(sum(not chunk.text.strip() for chunk in chunks), len(chunks)),
        "heading_context": _rate(heading_hits, heading_units),
        "table_header": _rate(header_hits, header_units, empty_reason="no table Chunk with confirmed headers"),
        "table_rows": _rate(unique_rows, expected_tables),
        "text_source_coverage": _rate(coverage, sum(text_lengths.values())),
        "source_traceable": _rate(located, len(chunks)),
        "source_precision": dict(sorted(spans_by_precision.items())),
        "parent_child": _rate(parent_links, len(chunks)) if batch is not None else
        _not_measured("NOT_EVALUATED", "M2-05 froze relationships for Heading-aware only"),
        "visible_page_noise": _physical_noise([chunk.text for chunk in chunks], _required_noise(expected, filename)),
        "f02_row_evidence": _matched_f02(document, chunks, expected),
    }


def _parse_metrics(proof, payload, values, markers):
    quality = proof["quality"]
    if proof["status"] in {"SUCCESS", "DEGRADED"}:
        metrics = {key: _rate(*quality[key]) for key in ("text", "headings", "source_anchors")}
        metrics["reading_order"] = _rate(int(quality["physical_reading_order"] == "PASS"), 1)
        metrics["visible_page_noise"] = _physical_noise(values, markers)
        non_noise = [line.strip() for value in values for line in value.splitlines()
                     if line.strip() and line.strip() not in markers]
        metrics["repeated_lines"] = _rate(len(non_noise) - len(set(non_noise)), len(non_noise))
        tables = {key: quality[key] for key in ("single_page_table", "continued_table", "grid_rows_and_merges",
                                                "identified_header", "sheet_tables_and_blanks",
                                                "csv_table_and_logical_coordinates")
                  if quality.get(key) in {"PASS", "FAIL"}}
        metrics["table_checks"] = _rate(sum(status == "PASS" for status in tables.values()), len(tables))
        metrics["table_checks"]["checks"] = tables
        if "pdf_boxes_matched" in quality:
            metrics["pdf_box_alignment"] = _rate(*quality["pdf_boxes_matched"])
    else:
        metrics = {key: _not_measured("NOT_RUN", "parser did not return a document")
                   for key in ("text", "headings", "source_anchors", "reading_order", "table_checks",
                               "visible_page_noise", "repeated_lines")}
    return {"status": proof["status"], "error": proof["error"], "stable": proof["stable"],
            "quality": metrics, "details": quality, "source_output_sha256": sha256(payload).hexdigest(),
            "performance": {"median_seconds": proof["median_seconds"], "max_seconds": proof["max_seconds"],
                            "peak_parser_mib": proof["peak_parser_mib"], "trials": proof["parser_process_trials"]}}


def _require_same(actual, expected, label):
    if actual != expected:
        raise ValueError(f"{label}: fresh output differs from frozen result")


def _evaluate_samples(parser_dir):
    proof = _read(parser_dir / "summary.json")
    if proof["acceptance"]["status"] != "PASS" or len(proof["files"]) != 8 or proof["trials"] != TRIALS:
        raise ValueError("fresh parser evaluation did not pass")
    files = {}
    totals = {mode: Counter() for mode in ("legacy", *STRATEGIES)}
    for filename, entry in proof["files"].items():
        source = FIXTURES / "source" / filename
        expected_path = FIXTURES / "expected" / f"{source.name[:3]}.json"
        expected = _read(expected_path)
        _require_same(sha256(source.read_bytes()).hexdigest(), entry["input_sha256"], filename)
        markers = _required_noise(expected, filename)
        legacy_proof, canonical_proof = entry["legacy"], entry["canonical"]
        legacy_path, canonical_path = (parser_dir / mode["output"] for mode in (legacy_proof, canonical_proof))
        for path in (legacy_path, canonical_path):
            _require_same(_read(path), _read(FROZEN_PARSERS / path.name), path.name)
        old = _read(legacy_path)
        document = CanonicalDocument.from_json(canonical_path.read_bytes())
        entry_out = {
            "input_sha256": entry["input_sha256"],
            "expected_sha256": sha256(expected_path.read_bytes()).hexdigest(),
            "parsers": {
                "legacy": _parse_metrics(legacy_proof, legacy_path.read_bytes(),
                                         [segment["text"] for segment in old.get("segments", [])], markers),
                "canonical": _parse_metrics(canonical_proof, canonical_path.read_bytes(),
                                            [block.text for block in document.blocks], markers),
            },
            "pipelines": {},
        }
        files[filename] = entry_out
        pipelines = entry_out["pipelines"]
        if legacy_proof["status"] == "SUCCESS":
            legacy_chunks, perf = _repeat(lambda: build_document_chunks(old, LEGACY_BUDGET, LEGACY_OVERLAP))
            pipelines["legacy"] = {"status": "SUCCESS", "metrics": _legacy_metrics(
                legacy_chunks, old["segments"], markers), "chunker_performance": perf}
            totals["legacy"].update(documents=1, chunks=len(legacy_chunks))
        else:
            pipelines["legacy"] = {"status": "NOT_RUN", "reason": legacy_proof["error"], "metrics": None,
                                   "chunker_performance": None}
            totals["legacy"].update(rejected_documents=1)
        for strategy in STRATEGIES:
            chunks, perf = _repeat(lambda: chunk_document(document, strategy, CONFIG))
            frozen = FROZEN_CHUNKS / f"{source.stem}.{strategy}.json"
            _require_same([chunk.model_dump(mode="json") for chunk in chunks], _read(frozen)["chunks"],
                          frozen.name)
            batch = None
            if strategy == "heading-aware":
                batch = build_parent_child(document, chunks, section_level=2)
                frozen_batch = ParentChildBatch.model_validate_json(
                    (FROZEN_RELATIONS / f"{source.stem}.parent-child.json").read_bytes())
                _require_same(batch, frozen_batch, f"{filename}: parent-child")
            metrics = _new_metrics(document, chunks, expected, filename, batch)
            pipelines[strategy] = {"status": canonical_proof["status"], "metrics": metrics,
                                   "chunker_performance": perf}
            totals[strategy].update(documents=1, chunks=len(chunks), degraded_documents=int(
                canonical_proof["status"] == "DEGRADED"))
            if (not chunks or any(metrics[key]["numerator"] for key in ("over_budget", "empty"))
                    or any(metric["status"] == "MEASURED" and metric["rate"] != 1
                           for metric in (metrics[key] for key in ("table_rows", "table_header",
                                                                  "text_source_coverage",
                                                                  "source_traceable",
                                                                  "parent_child", "f02_row_evidence")))):
                raise ValueError(f"{filename}/{strategy}: structural evaluation failed: {metrics}")
    return {"schema_version": VERSION, "scope": "offline_fixture_quality",
            "trials": {"parser": TRIALS, "chunker": TRIALS, "chunker_warmup": 1},
            "peak_scope": proof["peak_scope"], "runtime": proof["runtime"], "dependencies": proof["dependencies"],
            "percentile": "nearest-rank", "retrieval": {"status": "NOT_EVALUATED",
                                                        "reason": "no confirmed isolated retrieval environment"},
            "files": files, "totals": {mode: dict(values) for mode, values in totals.items()}}


def _fraction(metric):
    if metric["status"] != "MEASURED":
        return "—"
    return f'{metric["numerator"]}/{metric["denominator"]}'


def render_report(report):
    text = [
        "# M2-06 · 离线评测报告", "", "## 范围与判读", "",
        "同一批 8 个原始文件；旧 Parser + 生产使用的旧 Chunker，对照新 Parser + 三种 Chunker。",
        "解析与切块完成后才使用 Expected 打分。无隔离检索环境，未测 Recall@K、MRR、nDCG@K。",
        "本报告只证明固定样本范围内的解析与切块质量，不代表上线或检索质量提升。", "",
        "## 解析对照", "",
        "| 文件 | 路径 | 结果 | 文本 | 标题 | 来源 | 顺序 | 表格检查 | 页噪声行 | 重复行 | 解析中位秒 | 解析进程峰值 MiB |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for name, entry in report["files"].items():
        for mode, parser in entry["parsers"].items():
            quality = parser["quality"]
            fields = [_fraction(quality[key]) for key in ("text", "headings", "source_anchors", "reading_order",
                      "table_checks", "visible_page_noise", "repeated_lines")]
            perf = parser["performance"]
            text.append("| " + " | ".join(map(str, [name, mode, parser["status"], *fields,
                        f'{perf["median_seconds"]:.4f}', perf["peak_parser_mib"]])) + " |")
    text.extend(["", "页噪声按 Expected 明确标注的页眉/页脚整行计数；解析中的结构化页眉页脚仍计入。",
                 "重复行是去掉上述页噪声后、完全相同的非空文本行的超额次数，不自动判错。",
                 "旧分段和新 Block/表格的序列化行粒度不同，不能只看比例就断言噪声增减。",
                 f'内存范围：{report["peak_scope"]}。', "", "## 四条切块链路", "",
                 "| 文件 | 策略 | 结果 | 块数 | 字节均值 / P50 / P95 | 超长 | 空块 | 标题 | 表头 | 来源 | 父子 | F02 同行 | 切块中位毫秒 |",
                 "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |"])
    for name, entry in report["files"].items():
        for mode, pipeline in entry["pipelines"].items():
            metrics = pipeline["metrics"]
            if metrics is None:
                values = ["—"] * 10
            else:
                size = metrics["length_utf8_bytes"]
                values = [metrics["count"], f'{size["mean"]} / {size["p50"]} / {size["p95"]}' if size else "—"]
                values.extend(_fraction(metrics[key]) for key in ("over_budget", "empty", "heading_context",
                              "table_header", "source_traceable", "parent_child"))
                values.append(_fraction(metrics["f02_row_evidence"]) if "f02_row_evidence" in metrics else "—")
                values.append(f'{1000 * pipeline["chunker_performance"]["median_seconds"]:.3f}')
            text.append("| " + " | ".join(map(str, [name, mode, pipeline["status"], *values])) + " |")
    text.extend(["", "— 表示未运行、不适用或未测；原因在 JSON。旧预算 800 字符，新预算 480 估算 token，",
                 "分别判断超限；长度另用正文 UTF-8 字节横向比较。P50/P95 使用最近秩。",
                 "标题分母是各 Child 的来源块涉及的标题引用；同一 Child 的同一标题只算一次。",
                 "表头分母是具有确认表头的表格 Child；F04 的未知表头不当作通过。",
                 "旧来源指标只验证回到 legacy segment 的页/段和字符范围，不等同于新 locator 的精度。",
                 "父子完整率只覆盖 Heading-aware；其他策略不报 0%。", "", "## 实测结论", ""])
    for mode, total in report["totals"].items():
        text.append(f'- {mode}：{total["documents"]} 份文档、{total["chunks"]} 个 Chunk；'
                    f'拒绝 {total.get("rejected_documents", 0)} 份，降级 {total.get("degraded_documents", 0)} 份。')
    comparable = [entry for entry in report["files"].values() if entry["pipelines"]["legacy"]["status"] == "SUCCESS"]
    for mode in ("legacy", "canonical"):
        compared = [entry["parsers"][mode] for entry in comparable]
        text_hits = sum(item["quality"]["text"]["numerator"] for item in compared)
        text_units = sum(item["quality"]["text"]["denominator"] for item in compared)
        headings = [item["quality"]["headings"] for item in compared
                    if item["quality"]["headings"]["status"] == "MEASURED"]
        costs = [item["performance"]["peak_parser_mib"] for item in compared]
        text.append(f'- 共同可解析的 {len(compared)} 份 / {mode}：文本 {text_hits}/{text_units}，标题 '
                    f'{sum(item["numerator"] for item in headings)}/{sum(item["denominator"] for item in headings)}；'
                    f'样本最大解析进程峰值 {max(costs)} MiB。')
    text.extend(["- F04 按 M2-03 的已批准降级处理：保留数据和合并，未知表头不推断。",
                 "- F02 的结构断言核对整行值、Child 页码及表头页码，不把两个字符串分别出现当作证据。",
                 "- Vue 调试页和最终 15 项总验收不在本次 CLI 结果内。", ""])
    return "\n".join(text)


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    commands = cli.add_subparsers(dest="command", required=True)
    run = commands.add_parser("run")
    run.add_argument("--output-dir", required=True, type=Path)
    report = commands.add_parser("report")
    report.add_argument("result", type=Path)
    args = cli.parse_args()
    if args.command == "report":
        result = _read(args.result)
        if result["schema_version"] != VERSION:
            cli.error("unsupported result schema_version")
        sys.stdout.buffer.write(render_report(result).encode("utf-8"))
        return 0
    output = args.output_dir.resolve()
    if output.exists():
        cli.error("--output-dir must point to a new directory")
    output.mkdir(parents=True, exist_ok=False)
    subprocess.run([sys.executable, "-X", "utf8", "-B", str(ROOT / "scripts/compare_document_parsers.py"),
                    "--output-dir", str(output / "parsers")], cwd=ROOT, check=True)
    result = _evaluate_samples(output / "parsers")
    _write(output / "summary.json", result)
    with (output / "report.md").open("x", encoding="utf-8", newline="\n") as stream:
        stream.write(render_report(result))
    print(f"Offline evaluation: {len(result['files'])} sources, {len(result['totals'])} pipelines; {output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
