#!/usr/bin/env python3
"""
merge-subdomain-graphs.py — Merge subdomain knowledge-graph files into one.

Auto-discovers *knowledge-graph*.json files in .beacon/
(excluding knowledge-graph.json itself), loads the existing
knowledge-graph.json as a base if present, and merges everything
into a single knowledge-graph.json.

Usage:
    python merge-subdomain-graphs.py <project-root> [file1.json file2.json ...]

If no files are specified, auto-discovers subdomain graphs. The main
knowledge-graph.json is loaded as a base but never as a discovery input
(prevents self-merging on repeated runs).

Output:
    <project-root>/.beacon/knowledge-graph.json
"""

import json
import sys
from collections import Counter
from pathlib import Path
from typing import Any


def _num(v: Any) -> float:
    """Coerce a value to float for safe comparison (handles string weights)."""
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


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


def load_graph(path: Path) -> dict[str, Any] | None:
    """Load and minimally validate a knowledge graph JSON file."""
    try:
        data = json.loads(_safe_read_text(path))
    except (OSError, json.JSONDecodeError) as e:
        print(f"  Skipping {path.name}: {e}", file=sys.stderr)
        return None

    # Must have at minimum nodes and edges arrays
    if not isinstance(data.get("nodes"), list) or not isinstance(data.get("edges"), list):
        print(f"  Skipping {path.name}: missing nodes or edges array", file=sys.stderr)
        return None

    return data


def _merge_nodes(
    graphs: list[dict[str, Any]],
    node_dedup_by_type: Counter[str],
    unfixable: list[str],
) -> dict[str, dict]:
    """Deduplicate nodes by id (later occurrence wins). Records dedups + missing ids."""
    nodes_by_id: dict[str, dict] = {}
    for g in graphs:
        for node in g.get("nodes", []):
            nid = node.get("id")
            if not nid:
                unfixable.append(f"Node with no 'id' (name={node.get('name', '?')}, type={node.get('type', '?')})")
                continue
            if nid in nodes_by_id:
                node_dedup_by_type[node.get("type", "?")] += 1
            nodes_by_id[nid] = node
    return nodes_by_id


def _add_edge(edge: dict, edges_by_key: dict[tuple[str, str, str], dict]) -> bool:
    """Insert/dedup one edge; higher weight wins. Returns True if it was a duplicate."""
    key = (edge.get("source", ""), edge.get("target", ""), edge.get("type", ""))
    existing = edges_by_key.get(key)
    if existing is None:
        edges_by_key[key] = edge
        return False
    if _num(edge.get("weight", 0)) > _num(existing.get("weight", 0)):
        edges_by_key[key] = edge
    return True


def _dedup_edges(graphs: list[dict[str, Any]]) -> tuple[dict[tuple[str, str, str], dict], int]:
    """Deduplicate edges by (source, target, type); higher weight wins. Returns (edges, dedup_count)."""
    edge_dedup_count = 0
    edges_by_key: dict[tuple[str, str, str], dict] = {}
    for g in graphs:
        for edge in g.get("edges", []):
            if _add_edge(edge, edges_by_key):
                edge_dedup_count += 1
    return edges_by_key, edge_dedup_count


def _filter_valid_edges(
    edges_by_key: dict[tuple[str, str, str], dict],
    node_ids: set[str],
    unfixable: list[str],
) -> list[dict]:
    """Drop edges referencing missing nodes, recording each drop in unfixable."""
    valid_edges: list[dict] = []
    for e in edges_by_key.values():
        src, tgt = e.get("source", ""), e.get("target", "")
        if src in node_ids and tgt in node_ids:
            valid_edges.append(e)
            continue
        missing = []
        if src not in node_ids:
            missing.append(f"source '{src}'")
        if tgt not in node_ids:
            missing.append(f"target '{tgt}'")
        unfixable.append(f"Edge {src} → {tgt} ({e.get('type', '?')}): dropped, missing {', '.join(missing)}")
    return valid_edges


def _merge_layers(graphs: list[dict[str, Any]], node_ids: set[str]) -> tuple[dict[str, dict], int]:
    """Merge layers by id (union nodeIds), drop dangling refs. Returns (layers, dropped_refs)."""
    layers_by_id: dict[str, dict] = {}
    for g in graphs:
        for layer in g.get("layers", []):
            lid = layer.get("id", "")
            if lid in layers_by_id:
                existing_ids = set(layers_by_id[lid].get("nodeIds", []))
                existing_ids.update(layer.get("nodeIds", []))
                layers_by_id[lid]["nodeIds"] = list(existing_ids)
            else:
                layers_by_id[lid] = {**layer}

    dropped_layer_refs = 0
    for layer in layers_by_id.values():
        before = len(layer.get("nodeIds", []))
        layer["nodeIds"] = [nid for nid in layer.get("nodeIds", []) if nid in node_ids]
        dropped_layer_refs += before - len(layer["nodeIds"])
    return layers_by_id, dropped_layer_refs


def _merge_tour_step(step: dict, title_to_step: dict[str, dict], all_tour_steps: list[dict]) -> None:
    """Merge one tour step into the accumulator by title (union nodeIds, keep longer description)."""
    title = step.get("title", "")
    if title not in title_to_step:
        new_step = {**step}
        title_to_step[title] = new_step
        all_tour_steps.append(new_step)
        return
    existing = title_to_step[title]
    for nid in step.get("nodeIds", []):
        if nid not in existing.get("nodeIds", []):
            existing.setdefault("nodeIds", []).append(nid)
    if len(step.get("description", "")) > len(existing.get("description", "")):
        existing["description"] = step["description"]


def _merge_tour(graphs: list[dict[str, Any]], node_ids: set[str]) -> tuple[list[dict], int]:
    """Concatenate tours merging same-titled steps, drop dangling refs, re-number. Returns (steps, dropped)."""
    all_tour_steps: list[dict] = []
    title_to_step: dict[str, dict] = {}
    for g in graphs:
        for step in g.get("tour", []):
            _merge_tour_step(step, title_to_step, all_tour_steps)

    dropped_tour_refs = 0
    for i, step in enumerate(all_tour_steps, start=1):
        step["order"] = i
        before = len(step.get("nodeIds", []))
        step["nodeIds"] = [nid for nid in step.get("nodeIds", []) if nid in node_ids]
        dropped_tour_refs += before - len(step["nodeIds"])
    return all_tour_steps, dropped_tour_refs


def _extend_unique(target: list[str], values: list[str]) -> None:
    """Append items from values to target, preserving order and skipping existing entries."""
    for v in values:
        if v not in target:
            target.append(v)


def _merge_project(graphs: list[dict[str, Any]]) -> dict[str, Any]:
    """Merge per-graph project metadata into a single project block."""
    languages: list[str] = []
    frameworks: list[str] = []
    descriptions: list[str] = []
    latest_at = ""
    latest_hash = ""
    project_name = ""

    for g in graphs:
        proj = g.get("project", {})
        project_name = proj.get("name", "") or project_name
        _extend_unique(languages, proj.get("languages", []))
        _extend_unique(frameworks, proj.get("frameworks", []))
        desc = proj.get("description", "")
        if desc and desc not in descriptions:
            descriptions.append(desc)
        analyzed = proj.get("analyzedAt", "")
        if analyzed > latest_at:
            latest_at = analyzed
            latest_hash = proj.get("gitCommitHash", latest_hash)

    return {
        "name": project_name,
        "languages": languages,
        "frameworks": frameworks,
        "description": " | ".join(descriptions) if len(descriptions) > 1 else (descriptions[0] if descriptions else ""),
        "analyzedAt": latest_at,
        "gitCommitHash": latest_hash,
    }


def _fixed_lines(
    node_dedup_by_type: Counter[str],
    edge_dedup_count: int,
    dropped_layer_refs: int,
    dropped_tour_refs: int,
) -> list[str]:
    """Build the per-correction lines for the "Fixed" report section."""
    lines: list[str] = []
    for ntype, count in node_dedup_by_type.most_common():
        lines.append(f"  {count:>4} × duplicate '{ntype}' nodes removed (kept later)")
    if edge_dedup_count:
        lines.append(f"  {edge_dedup_count:>4} × duplicate edges removed (kept higher weight)")
    if dropped_layer_refs:
        lines.append(f"  {dropped_layer_refs:>4} × dangling layer nodeId refs removed")
    if dropped_tour_refs:
        lines.append(f"  {dropped_tour_refs:>4} × dangling tour nodeId refs removed")
    return lines


def _build_report(
    graphs: list[dict[str, Any]],
    counts: dict[str, int],
    node_dedup_by_type: Counter[str],
    unfixable: list[str],
) -> list[str]:
    """Assemble the human-readable merge report lines."""
    report: list[str] = []
    report.append(f"Input: {counts['input_nodes']} nodes, {counts['input_edges']} edges (from {len(graphs)} graphs)")

    fixed_lines = _fixed_lines(
        node_dedup_by_type,
        counts["edge_dedup"],
        counts["dropped_layer_refs"],
        counts["dropped_tour_refs"],
    )
    if fixed_lines:
        total_fixed = (
            sum(node_dedup_by_type.values())
            + counts["edge_dedup"]
            + counts["dropped_layer_refs"]
            + counts["dropped_tour_refs"]
        )
        report.append("")
        report.append(f"Fixed ({total_fixed} corrections):")
        report.extend(fixed_lines)

    if unfixable:
        report.append("")
        report.append(f"Could not fix ({len(unfixable)} issues — needs agent review):")
        for detail in unfixable:
            report.append(f"  - {detail}")

    report.append("")
    report.append(
        f"Output: {counts['out_nodes']} nodes, {counts['out_edges']} edges, "
        f"{counts['out_layers']} layers, {counts['out_tour']} tour steps"
    )
    return report


def merge_graphs(graphs: list[dict[str, Any]]) -> tuple[dict[str, Any], list[str]]:
    """Merge multiple knowledge graph dicts into one. Returns (merged, report_lines)."""
    node_dedup_by_type: Counter[str] = Counter()
    unfixable: list[str] = []

    total_input_nodes = sum(len(g.get("nodes", [])) for g in graphs)
    total_input_edges = sum(len(g.get("edges", [])) for g in graphs)

    nodes_by_id = _merge_nodes(graphs, node_dedup_by_type, unfixable)
    node_ids = set(nodes_by_id.keys())

    edges_by_key, edge_dedup_count = _dedup_edges(graphs)
    valid_edges = _filter_valid_edges(edges_by_key, node_ids, unfixable)

    layers_by_id, dropped_layer_refs = _merge_layers(graphs, node_ids)
    all_tour_steps, dropped_tour_refs = _merge_tour(graphs, node_ids)

    counts = {
        "input_nodes": total_input_nodes,
        "input_edges": total_input_edges,
        "edge_dedup": edge_dedup_count,
        "dropped_layer_refs": dropped_layer_refs,
        "dropped_tour_refs": dropped_tour_refs,
        "out_nodes": len(nodes_by_id),
        "out_edges": len(valid_edges),
        "out_layers": len(layers_by_id),
        "out_tour": len(all_tour_steps),
    }
    report = _build_report(graphs, counts, node_dedup_by_type, unfixable)

    merged: dict[str, Any] = {
        "version": "1.0.0",
        "project": _merge_project(graphs),
        "nodes": list(nodes_by_id.values()),
        "edges": valid_edges,
        "layers": list(layers_by_id.values()),
        "tour": all_tour_steps,
    }

    return merged, report


def _resolve_graph_files(ua_dir: Path) -> list[Path]:
    """Resolve the subdomain graph files to merge from argv or auto-discovery."""
    if len(sys.argv) > 2:
        # Explicit file list
        return [Path(f).resolve() for f in sys.argv[2:]]
    # Auto-discover subdomain graphs — exclude the main output file
    # to avoid self-merging on repeated runs
    return sorted(
        p for p in ua_dir.glob("*knowledge-graph*.json")
        if p.name != "knowledge-graph.json"
    )


def _load_input_graphs(graph_files: list[Path], output_path: Path) -> list[dict[str, Any]]:
    """Load subdomain graphs, then prepend the existing main graph as a base if present."""
    graphs: list[dict[str, Any]] = []
    for f in graph_files:
        g = load_graph(f)
        if g is not None:
            graphs.append(g)
            node_count = len(g.get("nodes", []))
            edge_count = len(g.get("edges", []))
            print(f"    Loaded {f.name}: {node_count} nodes, {edge_count} edges", file=sys.stderr)

    if not graphs:
        print("Error: no valid subdomain graphs loaded", file=sys.stderr)
        sys.exit(1)

    # Load the existing main graph as base (if it exists)
    if output_path.exists():
        base = load_graph(output_path)
        if base:
            node_count = len(base.get("nodes", []))
            edge_count = len(base.get("edges", []))
            print(f"    Loaded base knowledge-graph.json: {node_count} nodes, {edge_count} edges", file=sys.stderr)
            graphs.insert(0, base)  # Base first — subdomain data wins on conflict

    return graphs


def main() -> None:
    if len(sys.argv) < 2:
        print("Usage: python merge-subdomain-graphs.py <project-root> [file1.json file2.json ...]", file=sys.stderr)
        sys.exit(1)

    project_root = Path(sys.argv[1]).resolve()
    ua_dir = project_root / ".beacon"

    if not ua_dir.is_dir():
        print(f"Error: {ua_dir} does not exist", file=sys.stderr)
        sys.exit(1)

    output_path = ua_dir / "knowledge-graph.json"

    graph_files = _resolve_graph_files(ua_dir)
    if not graph_files:
        print("No subdomain graphs found to merge", file=sys.stderr)
        sys.exit(0)

    print(f"Found {len(graph_files)} subdomain graphs:", file=sys.stderr)
    for f in graph_files:
        print(f"  - {f.name}", file=sys.stderr)

    graphs = _load_input_graphs(graph_files, output_path)

    # Merge
    merged, report = merge_graphs(graphs)

    # Print report
    print("", file=sys.stderr)
    for line in report:
        print(line, file=sys.stderr)

    # Write output
    output_path.write_text(json.dumps(merged, indent=2, ensure_ascii=False), encoding="utf-8")

    size_kb = output_path.stat().st_size / 1024
    print(f"\nWritten to {output_path} ({size_kb:.0f} KB)", file=sys.stderr)


if __name__ == "__main__":
    main()
