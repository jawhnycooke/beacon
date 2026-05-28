#!/usr/bin/env python3
"""
merge-batch-graphs.py — Merge and normalize batch analysis results.

Combines batch-*.json files from the intermediate directory into a single
assembled graph with normalized IDs, complexity values, and cleaned edges.

Called at the end of Phase 2 of /beacon. Phase 3 (ASSEMBLE REVIEW)
then reviews the output for semantic issues the script cannot catch.

Usage:
    python merge-batch-graphs.py <project-root>

Input:
    <project-root>/.beacon/intermediate/batch-*.json

Output:
    <project-root>/.beacon/intermediate/assembled-graph.json
"""

import json
import re
import sys
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

# Make sibling modules importable whether this script is run directly
# (`python merge-batch-graphs.py`) or loaded by the test harness via
# importlib-by-path. No other skill script imports these siblings.
sys.path.insert(0, str(Path(__file__).resolve().parent))

from _id_normalize import (
    TYPE_TO_PREFIX,
    classify_id_fix,
    normalize_complexity,
    normalize_node_id,
)
from _tested_by_linker import link_tests


# ── Configuration ─────────────────────────────────────────────────────────

# Mirrors packages/core/src/schema.ts so the dashboard validator has nothing
# left to auto-correct for the `direction` field on merged graphs.
_DIRECTION_ALIASES: dict[str, str] = {"both": "bidirectional", "mutual": "bidirectional"}
_VALID_DIRECTIONS: frozenset[str] = frozenset({"forward", "backward", "bidirectional"})


def normalize_direction(value: Any) -> str:
    """Canonicalize an edge `direction` value to one of the schema enum members."""
    candidate = value.lower() if isinstance(value, str) else ""
    candidate = _DIRECTION_ALIASES.get(candidate, candidate)
    if candidate not in _VALID_DIRECTIONS:
        return "forward"
    return candidate


def _num(v: Any) -> float:
    """Coerce a value to float for safe comparison (handles string weights)."""
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


# ── Batch loading ─────────────────────────────────────────────────────────

_MAX_READ_BYTES = 50 * 1024 * 1024  # 50 MB safety cap


def _safe_read_text(path: Path) -> str:
    """Read a regular in-root file, rejecting symlinks and capping size."""
    if path.is_symlink():
        raise OSError(f"refusing to follow symlink: {path}")
    if not path.is_file():
        raise OSError(f"not a regular file: {path}")
    if path.stat().st_size > _MAX_READ_BYTES:
        raise OSError(f"file exceeds size cap: {path}")
    return path.read_text(encoding="utf-8")


def load_batch(path: Path) -> dict[str, Any] | None:
    """Load a batch JSON file, tolerating malformed files."""
    try:
        data = json.loads(_safe_read_text(path))
    except (OSError, json.JSONDecodeError) as e:
        print(f"  Warning: skipping {path.name}: {e}", file=sys.stderr)
        return None

    if not isinstance(data.get("nodes"), list):
        print(f"  Warning: skipping {path.name}: missing or invalid 'nodes' array", file=sys.stderr)
        return None
    if not isinstance(data.get("edges"), list):
        print(f"  Warning: skipping {path.name}: missing or invalid 'edges' array", file=sys.stderr)
        return None

    return data


# ── Main merge + normalize ────────────────────────────────────────────────

@dataclass
class _MergeStats:
    """Counters and detail lists accumulated while merging/normalizing batches.

    Drives the human-readable report. Field names map 1:1 to report sections.
    """

    total_input_nodes: int = 0
    total_input_edges: int = 0
    id_fix_patterns: Counter[str] = field(default_factory=Counter)
    complexity_fix_patterns: Counter[str] = field(default_factory=Counter)
    complexity_unknown_patterns: Counter[str] = field(default_factory=Counter)
    unknown_node_types: Counter[str] = field(default_factory=Counter)
    unfixable: list[str] = field(default_factory=list)
    edges_rewritten: int = 0
    duplicate_count: int = 0
    tested_by_added: int = 0
    tested_by_dropped: int = 0
    tested_by_tagged: int = 0
    tested_by_swapped: int = 0
    output_node_count: int = 0
    output_edge_count: int = 0


def _combine_batches(
    batches: list[dict[str, Any]],
) -> tuple[list[dict], list[dict]]:
    """Step 1: concatenate all nodes and edges across batches."""
    all_nodes: list[dict] = []
    all_edges: list[dict] = []
    for batch in batches:
        all_nodes.extend(batch.get("nodes", []))
        all_edges.extend(batch.get("edges", []))
    return all_nodes, all_edges


def _normalize_node_ids(
    all_nodes: list[dict], stats: _MergeStats
) -> tuple[list[dict], dict[str, str]]:
    """Step 2: normalize node IDs in place; build the original→corrected map.

    Records id-fix patterns, unknown node types, and id-less nodes on `stats`.
    Returns (nodes_with_ids, id_mapping).
    """
    id_mapping: dict[str, str] = {}
    nodes_with_ids: list[dict] = []
    for i, node in enumerate(all_nodes):
        original_id = node.get("id")
        if not original_id:
            stats.unfixable.append(
                f"Node[{i}] has no 'id' field "
                f"(name={node.get('name', '?')}, type={node.get('type', '?')})"
            )
            continue

        # Flag unknown node types
        node_type = node.get("type", "")
        if node_type and node_type not in TYPE_TO_PREFIX:
            stats.unknown_node_types[node_type] += 1

        nodes_with_ids.append(node)
        corrected_id = normalize_node_id(original_id, node)
        if corrected_id != original_id:
            pattern = classify_id_fix(original_id, corrected_id)
            stats.id_fix_patterns[pattern] += 1
            id_mapping[original_id] = corrected_id
            node["id"] = corrected_id
    return nodes_with_ids, id_mapping


def _normalize_complexities(nodes_with_ids: list[dict], stats: _MergeStats) -> None:
    """Step 3: normalize each node's complexity in place; record fix/unknown
    patterns on `stats`."""
    for node in nodes_with_ids:
        original = node.get("complexity")
        normalized, status = normalize_complexity(original)

        if status == "mapped":
            orig_repr = repr(original) if not isinstance(original, str) else f'"{original}"'
            stats.complexity_fix_patterns[f"{orig_repr} → \"{normalized}\""] += 1
        elif status == "unknown":
            orig_repr = repr(original) if not isinstance(original, str) else f'"{original}"'
            stats.complexity_unknown_patterns[
                f"complexity {orig_repr} → defaulted to \"moderate\""
            ] += 1

        node["complexity"] = normalized


def _rewrite_edge_refs(all_edges: list[dict], id_mapping: dict[str, str]) -> int:
    """Step 4: rewrite edge source/target through `id_mapping` in place.
    Returns the count of edges whose endpoints changed."""
    edges_rewritten = 0
    for edge in all_edges:
        src = edge.get("source", "")
        tgt = edge.get("target", "")
        new_src = id_mapping.get(src, src)
        new_tgt = id_mapping.get(tgt, tgt)
        if new_src != src or new_tgt != tgt:
            edges_rewritten += 1
            edge["source"] = new_src
            edge["target"] = new_tgt
    return edges_rewritten


def _dedupe_nodes(nodes_with_ids: list[dict]) -> tuple[dict[str, dict], int]:
    """Step 5: deduplicate nodes by ID (keep last). Returns
    (nodes_by_id, duplicate_count)."""
    duplicate_count = 0
    nodes_by_id: dict[str, dict] = {}
    for node in nodes_with_ids:
        nid = node.get("id", "")
        if nid in nodes_by_id:
            duplicate_count += 1
        nodes_by_id[nid] = node
    return nodes_by_id, duplicate_count


def _dedupe_edges(
    all_edges: list[dict], node_ids: set[str], stats: _MergeStats
) -> dict[tuple[str, str, str, str], dict]:
    """Step 6: canonicalize direction, drop dangling edges, dedup by
    (source, target, type, direction) keeping the heaviest weight.

    Direction is part of the dedup key so a `forward` edge does not silently
    overwrite a `bidirectional` one (or vice versa); they're different
    semantic relationships that the dashboard renders distinctly. Dropped
    dangling edges are recorded on `stats.unfixable`.
    """
    edges_by_key: dict[tuple[str, str, str, str], dict] = {}
    for edge in all_edges:
        src = edge.get("source", "")
        tgt = edge.get("target", "")
        etype = edge.get("type", "")
        direction = normalize_direction(edge.get("direction"))
        edge["direction"] = direction

        if src not in node_ids or tgt not in node_ids:
            missing = []
            if src not in node_ids:
                missing.append(f"source '{src}'")
            if tgt not in node_ids:
                missing.append(f"target '{tgt}'")
            stats.unfixable.append(
                f"Edge {src} → {tgt} ({etype}): dropped, missing {', '.join(missing)}"
            )
            continue

        key = (src, tgt, etype, direction)
        existing = edges_by_key.get(key)
        if existing is None or _num(edge.get("weight", 0)) > _num(existing.get("weight", 0)):
            edges_by_key[key] = edge
    return edges_by_key


def _build_fixed_section(stats: _MergeStats, report: list[str]) -> None:
    """Append the "Fixed" report section (grouped corrections)."""
    fixed_lines: list[str] = []
    for pattern, count in stats.id_fix_patterns.most_common():
        fixed_lines.append(f"  {count:>4} × {pattern}")
    for pattern, count in stats.complexity_fix_patterns.most_common():
        fixed_lines.append(f"  {count:>4} × complexity {pattern}")
    if stats.edges_rewritten:
        fixed_lines.append(f"  {stats.edges_rewritten:>4} × edge references rewritten after ID normalization")
    if stats.duplicate_count:
        fixed_lines.append(f"  {stats.duplicate_count:>4} × duplicate node IDs removed (kept last)")
    if stats.tested_by_swapped:
        fixed_lines.append(f"  {stats.tested_by_swapped:>4} × tested_by edges flipped (test → production became production → test)")
    if stats.tested_by_dropped:
        fixed_lines.append(f"  {stats.tested_by_dropped:>4} × tested_by edges dropped (orphan endpoint or test↔test / prod↔prod pair)")

    if not fixed_lines:
        return
    report.append("")
    total_fixes = (
        sum(stats.id_fix_patterns.values())
        + sum(stats.complexity_fix_patterns.values())
        + stats.edges_rewritten
        + stats.duplicate_count
        + stats.tested_by_swapped
        + stats.tested_by_dropped
    )
    report.append(f"Fixed ({total_fixes} corrections):")
    report.extend(fixed_lines)


def _build_unfixable_section(stats: _MergeStats, report: list[str]) -> None:
    """Append the "Could not fix" report section (grouped + individual)."""
    unfixable_total = (
        len(stats.unfixable)
        + sum(stats.complexity_unknown_patterns.values())
        + sum(stats.unknown_node_types.values())
    )
    if not unfixable_total:
        return
    report.append("")
    report.append(f"Could not fix ({unfixable_total} issues — needs agent review):")
    # Unknown node types (grouped by count)
    for ntype, count in stats.unknown_node_types.most_common():
        report.append(f"  {count:>4} × unknown node type \"{ntype}\" (not in schema, kept as-is)")
    # Unknown complexity patterns (grouped by count)
    for pattern, count in stats.complexity_unknown_patterns.most_common():
        report.append(f"  {count:>4} × {pattern}")
    # Individual unfixable items
    for detail in stats.unfixable:
        report.append(f"  - {detail}")


def _build_report(stats: _MergeStats) -> list[str]:
    """Assemble the full human-readable report from accumulated `stats`."""
    report: list[str] = []
    report.append(f"Input: {stats.total_input_nodes} nodes, {stats.total_input_edges} edges")

    _build_fixed_section(stats, report)

    # Tested-by linker section — separate from Fixed since these are net-new
    # additions, not corrections.
    if stats.tested_by_added or stats.tested_by_tagged:
        report.append("")
        report.append("Tested-by linker:")
        report.append(f"  {stats.tested_by_added:>4} × tested_by edges produced (path-convention supplement, production → test)")
        report.append(f"  {stats.tested_by_tagged:>4} × production nodes tagged \"tested\"")

    _build_unfixable_section(stats, report)

    # Output stats
    report.append("")
    report.append(f"Output: {stats.output_node_count} nodes, {stats.output_edge_count} edges")
    return report


def merge_and_normalize(batches: list[dict[str, Any]]) -> tuple[dict[str, Any], list[str]]:
    """Merge batch results and normalize. Returns (assembled_graph, report_lines)."""
    stats = _MergeStats()

    # ── Step 1: Combine all nodes and edges ──────────────────────────
    all_nodes, all_edges = _combine_batches(batches)
    stats.total_input_nodes = len(all_nodes)
    stats.total_input_edges = len(all_edges)

    # ── Step 2: Normalize node IDs and build ID mapping ──────────────
    nodes_with_ids, id_mapping = _normalize_node_ids(all_nodes, stats)

    # ── Step 3: Normalize complexity ─────────────────────────────────
    _normalize_complexities(nodes_with_ids, stats)

    # ── Step 4: Rewrite edge references ──────────────────────────────
    stats.edges_rewritten = _rewrite_edge_refs(all_edges, id_mapping)

    # ── Step 5: Deduplicate nodes by ID (keep last) ─────────────────
    nodes_by_id, stats.duplicate_count = _dedupe_nodes(nodes_with_ids)

    # ── Step 5b: Deterministic tested_by linker ──────────────────────
    # See module-level "Deterministic tested_by linker" section above.
    (
        stats.tested_by_added,
        stats.tested_by_dropped,
        stats.tested_by_tagged,
        stats.tested_by_swapped,
    ) = link_tests(nodes_by_id, all_edges)

    # ── Step 6: Deduplicate edges, drop dangling ─────────────────────
    edges_by_key = _dedupe_edges(all_edges, set(nodes_by_id.keys()), stats)

    stats.output_node_count = len(nodes_by_id)
    stats.output_edge_count = len(edges_by_key)
    report = _build_report(stats)

    assembled = {
        "nodes": list(nodes_by_id.values()),
        "edges": list(edges_by_key.values()),
    }

    return assembled, report


# ── Imports-edge recovery from importMap ──────────────────────────────────

def _load_import_map(scan_result_path: Path) -> tuple[dict[str, Any] | None, str | None]:
    """Load `scan-result.json#importMap`. Returns (import_map, skip_reason):
    on success (import_map, None); on any failure (None, skip_line)."""
    name = scan_result_path.name
    if not scan_result_path.is_file():
        return None, f"  importMap recovery skipped — {name} not found"
    try:
        scan = json.loads(scan_result_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as e:
        return None, f"  importMap recovery skipped — could not parse {name}: {e}"
    import_map = scan.get("importMap")
    if not isinstance(import_map, dict):
        return None, f"  importMap recovery skipped — no importMap field in {name}"
    return import_map, None


def _index_assembled(assembled: dict[str, Any]) -> tuple[set[str], set[tuple[str, str]]]:
    """Return (file_node_ids, existing_imports_edges) for the assembled graph."""
    file_node_ids: set[str] = set()
    for node in assembled["nodes"]:
        if node.get("type") == "file":
            file_node_ids.add(node.get("id", ""))

    existing: set[tuple[str, str]] = set()
    for edge in assembled["edges"]:
        if edge.get("type") == "imports":
            existing.add((edge.get("source", ""), edge.get("target", "")))
    return file_node_ids, existing


def _recover_targets_for_source(
    assembled: dict[str, Any],
    src_id: str,
    targets: list[Any],
    file_node_ids: set[str],
    existing: set[tuple[str, str]],
) -> tuple[int, int]:
    """Append recovered `imports` edges from `src_id` to each valid target.
    Mutates `assembled["edges"]` and `existing`. Returns
    (recovered, skipped_no_tgt_node)."""
    recovered = 0
    skipped_no_tgt_node = 0
    for tgt_path in targets:
        if not isinstance(tgt_path, str) or not tgt_path:
            continue
        tgt_id = f"file:{tgt_path}"
        if tgt_id not in file_node_ids:
            skipped_no_tgt_node += 1
            continue
        if src_id == tgt_id or (src_id, tgt_id) in existing:
            continue
        assembled["edges"].append({
            "source": src_id,
            "target": tgt_id,
            "type": "imports",
            "direction": "forward",
            "weight": 0.7,
            "recoveredFromImportMap": True,
        })
        existing.add((src_id, tgt_id))
        recovered += 1
    return recovered, skipped_no_tgt_node


def _recover_from_import_map(
    assembled: dict[str, Any],
    import_map: dict[str, Any],
    file_node_ids: set[str],
    existing: set[tuple[str, str]],
) -> tuple[int, int, int]:
    """Walk `import_map`, appending recovered `imports` edges to `assembled`.
    Returns (recovered, skipped_no_src_node, skipped_no_tgt_node)."""
    recovered = 0
    skipped_no_src_node = 0
    skipped_no_tgt_node = 0
    for src_path, targets in import_map.items():
        if not isinstance(targets, list):
            continue
        src_id = f"file:{src_path}"
        if src_id not in file_node_ids:
            if targets:
                skipped_no_src_node += 1
            continue
        rec, skip_tgt = _recover_targets_for_source(
            assembled, src_id, targets, file_node_ids, existing
        )
        recovered += rec
        skipped_no_tgt_node += skip_tgt
    return recovered, skipped_no_src_node, skipped_no_tgt_node


def _recovery_report_lines(
    recovered: int,
    import_map_size: int,
    skipped_no_src_node: int,
    skipped_no_tgt_node: int,
) -> list[str]:
    """Build the importMap-recovery report lines."""
    lines: list[str] = []
    lines.append(
        f"  Recovered {recovered} `imports` edges from importMap "
        f"({import_map_size} entries scanned)"
    )
    if skipped_no_src_node:
        lines.append(
            f"  Skipped {skipped_no_src_node} importMap source files "
            f"with no `file:` node in graph"
        )
    if skipped_no_tgt_node:
        lines.append(
            f"  Skipped {skipped_no_tgt_node} importMap target paths "
            f"with no `file:` node in graph"
        )
    return lines


def recover_imports_from_scan(
    assembled: dict[str, Any],
    scan_result_path: Path,
) -> tuple[int, list[str]]:
    """Re-emit any `imports` edges that exist in `scan-result.json#importMap`
    but never made it into a batch's output. The project-scanner's importMap
    is the deterministic source of truth for resolved internal imports;
    file-analyzer agents are expected to transcribe those into edges 1:1
    but in practice drop ~25% of them on real projects (orchestrator-side
    batch construction loses entries, agent-side enumeration drops more).

    Returns (recovered_count, report_lines).
    """
    import_map, skip_reason = _load_import_map(scan_result_path)
    if import_map is None:
        return 0, [skip_reason]

    file_node_ids, existing = _index_assembled(assembled)
    recovered, skipped_no_src_node, skipped_no_tgt_node = _recover_from_import_map(
        assembled, import_map, file_node_ids, existing
    )
    lines = _recovery_report_lines(
        recovered, len(import_map), skipped_no_src_node, skipped_no_tgt_node
    )
    return recovered, lines


# ── Main ──────────────────────────────────────────────────────────────────

def main() -> None:
    if len(sys.argv) < 2:
        print("Usage: python merge-batch-graphs.py <project-root>", file=sys.stderr)
        sys.exit(1)

    project_root = Path(sys.argv[1]).resolve()
    intermediate_dir = project_root / ".beacon" / "intermediate"

    if not intermediate_dir.is_dir():
        print(f"Error: {intermediate_dir} does not exist", file=sys.stderr)
        sys.exit(1)

    # Discover batch files, sorted by numeric index (not lexicographic)
    batch_files = sorted(
        intermediate_dir.glob("batch-*.json"),
        key=lambda p: int(re.search(r"batch-(\d+)", p.stem).group(1))
        if re.search(r"batch-(\d+)", p.stem)
        else 0,
    )
    if not batch_files:
        print("Error: no batch-*.json files found in intermediate/", file=sys.stderr)
        sys.exit(1)

    print(f"Found {len(batch_files)} batch files:", file=sys.stderr)

    # Load batches
    batches: list[dict[str, Any]] = []
    for f in batch_files:
        batch = load_batch(f)
        if batch is not None:
            batches.append(batch)
            n = len(batch.get("nodes", []))
            e = len(batch.get("edges", []))
            print(f"  {f.name}: {n} nodes, {e} edges", file=sys.stderr)

    if not batches:
        print("Error: no valid batch files loaded", file=sys.stderr)
        sys.exit(1)

    # Merge and normalize
    assembled, report = merge_and_normalize(batches)

    # Recover any imports edges file-analyzer batches dropped despite
    # `batchImportData` containing them. The project-scanner's importMap
    # is the deterministic source of truth.
    scan_result_path = intermediate_dir / "scan-result.json"
    recovered, recovery_report = recover_imports_from_scan(assembled, scan_result_path)
    if recovery_report:
        report.append("")
        report.append("Imports edge recovery:")
        report.extend(recovery_report)

    # Print report
    print("", file=sys.stderr)
    for line in report:
        print(line, file=sys.stderr)

    # Write output
    output_path = intermediate_dir / "assembled-graph.json"
    output_path.write_text(json.dumps(assembled, indent=2, ensure_ascii=False), encoding="utf-8")

    size_kb = output_path.stat().st_size / 1024
    print(f"\nWritten to {output_path} ({size_kb:.0f} KB)", file=sys.stderr)


if __name__ == "__main__":
    main()
