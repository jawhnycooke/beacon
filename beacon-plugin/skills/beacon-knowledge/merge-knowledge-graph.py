#!/usr/bin/env python3
"""
Merge script for Karpathy-pattern knowledge graphs.

Combines the deterministic scan-manifest.json with LLM analysis batches
(analysis-batch-*.json) into a final assembled knowledge graph.

Handles: entity deduplication, edge normalization, layer building from
index.md categories, tour generation from index.md section ordering.

Usage:
    python merge-knowledge-graph.py <wiki-directory>

Output:
    Writes assembled-graph.json to <wiki-directory>/.beacon/intermediate/
"""

import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

# ---------------------------------------------------------------------------
# Canonical type sets (must match core/src/types.ts)
# ---------------------------------------------------------------------------

VALID_NODE_TYPES = {
    "article", "entity", "topic", "claim", "source",
    # Codebase types (for cross-compatibility)
    "file", "function", "class", "module", "concept",
    "config", "document", "service", "table", "endpoint",
    "pipeline", "schema", "resource", "domain", "flow", "step",
}

VALID_EDGE_TYPES = {
    "cites", "contradicts", "builds_on", "exemplifies",
    "categorized_under", "authored_by", "related", "similar_to",
    # Codebase types
    "imports", "exports", "contains", "inherits", "implements",
    "calls", "subscribes", "publishes", "middleware",
    "reads_from", "writes_to", "transforms", "validates",
    "depends_on", "tested_by", "configures",
    "deploys", "serves", "provisions", "triggers",
    "migrates", "documents", "routes", "defines_schema",
    "contains_flow", "flow_step", "cross_domain",
}

NODE_TYPE_ALIASES = {
    "note": "article", "page": "article", "wiki_page": "article",
    "person": "entity", "actor": "entity", "organization": "entity",
    "tag": "topic", "category": "topic", "theme": "topic",
    "assertion": "claim", "decision": "claim", "thesis": "claim",
    "reference": "source", "raw": "source", "paper": "source",
}

EDGE_TYPE_ALIASES = {
    "references": "cites", "cites_source": "cites",
    "conflicts_with": "contradicts", "disagrees_with": "contradicts",
    "refines": "builds_on", "elaborates": "builds_on",
    "illustrates": "exemplifies", "instance_of": "exemplifies", "example_of": "exemplifies",
    "belongs_to": "categorized_under", "tagged_with": "categorized_under",
    "written_by": "authored_by", "created_by": "authored_by",
    "relates_to": "related", "related_to": "related",
}


# ---------------------------------------------------------------------------
# Normalization
# ---------------------------------------------------------------------------

def normalize_node_type(t: str) -> str:
    t = t.lower().strip()
    return NODE_TYPE_ALIASES.get(t, t)


def normalize_edge_type(t: str) -> str:
    t = t.lower().strip()
    return EDGE_TYPE_ALIASES.get(t, t)


def normalize_entity_name(name: str) -> str:
    """Normalize entity names for deduplication."""
    return re.sub(r'\s+', ' ', name.strip().lower())


# ---------------------------------------------------------------------------
# Merge pipeline
# ---------------------------------------------------------------------------

def _load_manifest(manifest_path: Path) -> dict:
    """Load the deterministic scan manifest, exiting if it is missing.

    Args:
        manifest_path: Path to scan-manifest.json.

    Returns:
        The parsed manifest dict.
    """
    if not manifest_path.is_file():
        print(f"Error: {manifest_path} not found. Run parse-knowledge-base.py first.",
              file=sys.stderr)
        sys.exit(1)
    return json.loads(manifest_path.read_text(encoding="utf-8"))


def _process_batch_node(
    node: dict,
    nodes: dict,
    entity_name_map: dict[str, str],
    dedup_remap: dict[str, str],
    report: dict,
) -> None:
    """Normalize and absorb a single LLM-analysis node, tracking entity dedup.

    Args:
        node: The raw node from a batch file.
        nodes: The accumulating id → node map (mutated).
        entity_name_map: normalized_name → entity_id map (mutated).
        dedup_remap: duplicate_id → canonical_id map (mutated).
        report: The running statistics dict (mutated).
    """
    node_type = normalize_node_type(node.get("type", ""))
    if node_type not in VALID_NODE_TYPES:
        print(f"[merge] Warning: Unknown node type '{node.get('type')}' — skipping",
              file=sys.stderr)
        return

    node["type"] = node_type
    node_id = node.get("id", "")

    # Entity deduplication — track remapping for edge fixup
    if node_type == "entity":
        norm_name = normalize_entity_name(node.get("name", ""))
        if norm_name in entity_name_map:
            # Map duplicate ID → canonical ID for edge remapping
            dedup_remap[node_id] = entity_name_map[norm_name]
            report["deduped_entities"] += 1
            return
        entity_name_map[norm_name] = node_id
        report["new_entities"] += 1
    elif node_type == "claim":
        report["new_claims"] += 1

    # Ensure required fields
    node.setdefault("summary", node.get("name", ""))
    node.setdefault("tags", [])
    node.setdefault("complexity", "simple")

    nodes[node_id] = node


def _process_batch_edge(
    edge: dict,
    nodes: dict,
    dedup_remap: dict[str, str],
    edges: list,
    report: dict,
) -> None:
    """Normalize and absorb a single LLM-analysis edge, dropping dangling ones.

    Args:
        edge: The raw edge from a batch file.
        nodes: The id → node map used to validate endpoints.
        dedup_remap: duplicate_id → canonical_id map for endpoint fixup.
        edges: The accumulating edge list (mutated).
        report: The running statistics dict (mutated).
    """
    edge_type = normalize_edge_type(edge.get("type", ""))
    if edge_type not in VALID_EDGE_TYPES:
        print(f"[merge] Warning: Unknown edge type '{edge.get('type')}' — "
              f"mapped to 'related'", file=sys.stderr)
        edge_type = "related"

    edge["type"] = edge_type
    edge.setdefault("direction", "forward")
    edge.setdefault("weight", 0.5)

    # Remap deduped entity IDs, then validate source/target exist
    src = dedup_remap.get(edge.get("source", ""), edge.get("source", ""))
    tgt = dedup_remap.get(edge.get("target", ""), edge.get("target", ""))
    edge["source"] = src
    edge["target"] = tgt
    if src in nodes and tgt in nodes:
        edges.append(edge)
        report["new_edges"] += 1
    else:
        report["dropped_edges"] += 1


def _apply_analysis_batches(
    intermediate: Path,
    nodes: dict,
    edges: list,
    report: dict,
) -> None:
    """Merge every analysis-batch-*.json file into nodes/edges in sorted order.

    Args:
        intermediate: The intermediate directory holding batch files.
        nodes: The id → node map (mutated).
        edges: The accumulating edge list (mutated).
        report: The running statistics dict (mutated).
    """
    batch_files = sorted(intermediate.glob("analysis-batch-*.json"))
    entity_name_map: dict[str, str] = {}  # normalized_name → entity_id
    dedup_remap: dict[str, str] = {}  # duplicate_id → canonical_id

    for bf in batch_files:
        report["batches"] += 1
        try:
            batch = json.loads(bf.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError) as e:
            print(f"[merge] Warning: Failed to load {bf.name}: {e}", file=sys.stderr)
            continue

        for node in batch.get("nodes", []):
            _process_batch_node(node, nodes, entity_name_map, dedup_remap, report)
        for edge in batch.get("edges", []):
            _process_batch_edge(edge, nodes, dedup_remap, edges, report)


def _dedup_edges(edges: list) -> list:
    """Drop duplicate edges, keying on (source, target, type) and keeping order.

    Args:
        edges: The full edge list (possibly containing duplicates).

    Returns:
        A new list with duplicates removed, preserving first-seen order.
    """
    seen: set[tuple[str, str, str]] = set()
    final_edges = []
    for edge in edges:
        key = (edge["source"], edge["target"], edge["type"])
        if key not in seen:
            seen.add(key)
            final_edges.append(edge)
    return final_edges


def _build_layer_maps(
    categories: list,
    final_edges: list,
    nodes: dict,
) -> tuple[dict[str, str], dict[str, list[str]]]:
    """Build the article→layer and layer→members maps from category topics.

    Args:
        categories: The manifest's category list.
        final_edges: The deduplicated edge list.
        nodes: The id → node map.

    Returns:
        A tuple of (article_layer_map, layer_members).
    """
    article_layer_map: dict[str, str] = {}  # article_id → layer_id
    layer_members: dict[str, list[str]] = {}  # layer_id → [node_ids]

    for cat in categories:
        cat_slug = cat["name"].lower().replace(" ", "-")
        layer_id = f"layer:{cat_slug}"
        topic_id = f"topic:{cat_slug}"
        members = [e["source"] for e in final_edges
                   if e["type"] == "categorized_under" and e["target"] == topic_id]
        if topic_id in nodes:
            members.append(topic_id)
        layer_members[layer_id] = members
        for mid in members:
            article_layer_map[mid] = layer_id

    return article_layer_map, layer_members


def _map_children_from_edges(final_edges: list, nodes: dict) -> dict[str, str]:
    """Map entity/claim nodes to a parent article via direct edges.

    Args:
        final_edges: The deduplicated edge list.
        nodes: The id → node map.

    Returns:
        A child_id → article_id map.
    """
    child_to_article: dict[str, str] = {}
    for edge in final_edges:
        src_type = nodes.get(edge["source"], {}).get("type", "")
        tgt_type = nodes.get(edge["target"], {}).get("type", "")
        # If an article connects to an entity/claim, map the child to the article
        if src_type == "article" and tgt_type in ("entity", "claim"):
            child_to_article.setdefault(edge["target"], edge["source"])
        elif tgt_type == "article" and src_type in ("entity", "claim"):
            child_to_article.setdefault(edge["source"], edge["target"])
    return child_to_article


def _build_bare_to_article(nodes: dict) -> dict[str, str]:
    """Build a reverse lookup of bare article filename → full article ID.

    e.g., "concept-aaak-compression" → "article:concepts/concept-aaak-compression"

    Args:
        nodes: The id → node map.

    Returns:
        A bare_name → article_id map.
    """
    bare_to_article: dict[str, str] = {}
    for nid in nodes:
        if nid.startswith("article:"):
            bare = nid.split("/")[-1] if "/" in nid else nid.replace("article:", "")
            bare_to_article[bare] = nid
    return bare_to_article


def _match_by_bare_name(stem: str, bare_to_article: dict[str, str]) -> str | None:
    """Match an orphan stem against bare article names by substring or suffix.

    Args:
        stem: The leading ID segment of the orphan node.
        bare_to_article: bare_name → article_id map.

    Returns:
        The matched article ID, or None.
    """
    for bare, aid in bare_to_article.items():
        if stem in bare or bare in stem:
            return aid
        # Also try: bare ends with -stem (e.g., "segment-brain" ends with "-brain")
        if bare.endswith(f"-{stem}") or bare.endswith(f"/{stem}"):
            return aid
    return None


def _match_by_article_text(node_name_lower: str, nodes: dict) -> str | None:
    """Match an orphan node name against article names and content text.

    Args:
        node_name_lower: The lowercased orphan node name.
        nodes: The id → node map.

    Returns:
        The matched article ID, or None.
    """
    for aid, anode in nodes.items():
        if not aid.startswith("article:"):
            continue
        # Match against article name
        if node_name_lower in anode.get("name", "").lower():
            return aid
        # Match against article content (wikilinks or text)
        content = (anode.get("knowledgeMeta", {}).get("content") or "").lower()
        if len(node_name_lower) >= 3 and node_name_lower in content:
            return aid
    return None


def _match_orphan_child(
    nid: str,
    node: dict,
    bare_to_article: dict[str, str],
    nodes: dict,
) -> str | None:
    """Resolve a parent article for a single orphan entity/claim node.

    Tries, in order: exact bare-name match, substring/suffix match, then a
    fallback against article names and content.

    Args:
        nid: The orphan node ID.
        node: The orphan node dict.
        bare_to_article: bare_name → article_id map.
        nodes: The id → node map.

    Returns:
        The matched article ID, or None.
    """
    raw = nid.split(":", 1)[1] if ":" in nid else nid
    stem = raw.split(":")[0]

    if stem in bare_to_article:
        return bare_to_article[stem]

    matched = _match_by_bare_name(stem, bare_to_article)
    if matched is not None:
        return matched

    if node.get("name"):
        return _match_by_article_text(node["name"].lower(), nodes)
    return None


def _assign_orphan_children(
    nodes: dict,
    child_to_article: dict[str, str],
) -> None:
    """Map orphan entity/claim nodes to a parent article by ID/name heuristics.

    Args:
        nodes: The id → node map.
        child_to_article: child_id → article_id map (mutated).
    """
    bare_to_article = _build_bare_to_article(nodes)
    for nid, node in nodes.items():
        if node["type"] in ("entity", "claim") and nid not in child_to_article:
            article_id = _match_orphan_child(nid, node, bare_to_article, nodes)
            if article_id is not None:
                child_to_article[nid] = article_id


def _place_children_in_layers(
    child_to_article: dict[str, str],
    article_layer_map: dict[str, str],
    layer_members: dict[str, list[str]],
) -> None:
    """Append each mapped child into its parent article's layer.

    Args:
        child_to_article: child_id → article_id map.
        article_layer_map: article_id → layer_id map (mutated).
        layer_members: layer_id → [node_ids] map (mutated).
    """
    for child_id, article_id in child_to_article.items():
        layer_id = article_layer_map.get(article_id)
        if layer_id and layer_id in layer_members:
            layer_members[layer_id].append(child_id)
            article_layer_map[child_id] = layer_id


def _build_layers(
    categories: list,
    layer_members: dict[str, list[str]],
    nodes: dict,
) -> list:
    """Build category layers plus an "Other" layer for uncategorized nodes.

    Args:
        categories: The manifest's category list.
        layer_members: layer_id → [node_ids] map.
        nodes: The id → node map.

    Returns:
        The assembled list of layer dicts.
    """
    layers = []
    for cat in categories:
        cat_name = cat["name"]
        cat_slug = cat_name.lower().replace(" ", "-")
        layer_id = f"layer:{cat_slug}"
        members = list(dict.fromkeys(layer_members.get(layer_id, [])))  # Dedup, keep order
        layers.append({
            "id": layer_id,
            "name": cat_name,
            "description": f"{cat_name} ({len(members)} nodes)",
            "nodeIds": members,
        })

    # Assign uncategorized nodes to an "Other" layer
    categorized_ids = set()
    for layer in layers:
        categorized_ids.update(layer["nodeIds"])
    uncategorized = [nid for nid in nodes if nid not in categorized_ids]
    if uncategorized:
        layers.append({
            "id": "layer:other",
            "name": "Other",
            "description": f"Uncategorized nodes ({len(uncategorized)})",
            "nodeIds": uncategorized,
        })
    return layers


def _build_tour(categories: list, final_edges: list, nodes: dict) -> list:
    """Build the guided tour from index.md category ordering.

    Args:
        categories: The manifest's category list.
        final_edges: The deduplicated edge list.
        nodes: The id → node map.

    Returns:
        The assembled list of tour-step dicts.
    """
    tour = []
    for i, cat in enumerate(categories):
        cat_slug = cat["name"].lower().replace(" ", "-")
        topic_id = f"topic:{cat_slug}"
        # Pick representative articles (up to 3 per category)
        members = [e["source"] for e in final_edges
                   if e["type"] == "categorized_under" and e["target"] == topic_id][:3]
        if not members and topic_id in nodes:
            members = [topic_id]
        if members:
            tour.append({
                "order": i + 1,
                "title": cat["name"],
                "description": f"Explore the {cat['name']} section ({cat['count']} articles)",
                "nodeIds": members,
            })
    return tour


def _detect_project_name(root: Path) -> str:
    """Detect a project name from an index.md H1, falling back to the dir name.

    Args:
        root: The wiki root directory.

    Returns:
        The detected project name.
    """
    project_name = root.name
    index_path = root / "wiki" / "index.md"
    if not index_path.is_file():
        index_path = root / "index.md"
    if index_path.is_file():
        text = index_path.read_text(encoding="utf-8", errors="replace")
        h1_match = re.search(r"^#\s+(.+)$", text, re.MULTILINE)
        if h1_match:
            project_name = h1_match.group(1).strip()
    return project_name


def _git_commit_hash(root: Path) -> str:
    """Return the current git commit hash for root, or "" if unavailable.

    Args:
        root: The directory to inspect.

    Returns:
        The commit hash, or an empty string.
    """
    try:
        import subprocess
        result = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            capture_output=True, text=True, cwd=str(root), timeout=5
        )
        if result.returncode == 0:
            return result.stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        pass
    return ""


def _safe_write_text(path: Path, text: str) -> None:
    """Write text, refusing to follow a symlink at the destination."""
    if path.is_symlink():
        raise OSError(f"refusing to write through symlink: {path}")
    path.write_text(text, encoding="utf-8")


def _print_report(report: dict, graph: dict, out_path: Path) -> None:
    """Emit the merge summary to stderr.

    Args:
        report: The running statistics dict.
        graph: The assembled graph.
        out_path: The path the graph was written to.
    """
    print(f"[merge] Input: {report['base_nodes']} scan nodes, "
          f"{report['base_edges']} scan edges, {report['batches']} analysis batches",
          file=sys.stderr)
    print(f"[merge] Added: {report['new_entities']} entities, "
          f"{report['new_claims']} claims, {report['new_edges']} edges "
          f"({report['deduped_entities']} deduped entities, "
          f"{report['dropped_edges']} dropped dangling edges)", file=sys.stderr)
    print(f"[merge] Output: {len(graph['nodes'])} nodes, {len(graph['edges'])} edges, "
          f"{len(graph['layers'])} layers, {len(graph['tour'])} tour steps", file=sys.stderr)
    print(f"[merge] Written: {out_path}", file=sys.stderr)


def merge(root: Path) -> dict:
    intermediate = root / ".beacon" / "intermediate"

    # Load scan manifest (deterministic base)
    manifest = _load_manifest(intermediate / "scan-manifest.json")
    nodes = {n["id"]: n for n in manifest["nodes"]}
    edges = list(manifest["edges"])

    report = {"base_nodes": len(nodes), "base_edges": len(edges),
              "batches": 0, "new_entities": 0, "new_claims": 0,
              "new_edges": 0, "deduped_entities": 0, "dropped_edges": 0}

    # Merge LLM analysis batches into nodes/edges
    _apply_analysis_batches(intermediate, nodes, edges, report)

    # Deduplicate edges
    final_edges = _dedup_edges(edges)

    # Build layer membership and place entity/claim children into article layers
    categories = manifest.get("categories", [])
    article_layer_map, layer_members = _build_layer_maps(categories, final_edges, nodes)
    child_to_article = _map_children_from_edges(final_edges, nodes)
    _assign_orphan_children(nodes, child_to_article)
    _place_children_in_layers(child_to_article, article_layer_map, layer_members)

    # Build layers and tour
    layers = _build_layers(categories, layer_members, nodes)
    tour = _build_tour(categories, final_edges, nodes)

    # Assemble final graph
    project_name = _detect_project_name(root)
    graph = {
        "version": "1.0.0",
        "kind": "knowledge",
        "project": {
            "name": project_name,
            "languages": ["markdown"],
            "frameworks": ["karpathy-wiki"],
            "description": f"Knowledge graph for {project_name}",
            "analyzedAt": datetime.now(timezone.utc).isoformat(),
            "gitCommitHash": _git_commit_hash(root),
        },
        "nodes": list(nodes.values()),
        "edges": final_edges,
        "layers": layers,
        "tour": tour,
    }

    # Write output
    out_path = intermediate / "assembled-graph.json"
    _safe_write_text(out_path, json.dumps(graph, indent=2))

    _print_report(report, graph, out_path)

    return graph


def main() -> None:
    if len(sys.argv) < 2:
        print("Usage: merge-knowledge-graph.py <wiki-directory>", file=sys.stderr)
        sys.exit(1)

    root = Path(sys.argv[1]).resolve()
    if not root.is_dir():
        print(f"Error: {root} is not a directory", file=sys.stderr)
        sys.exit(1)

    merge(root)


if __name__ == "__main__":
    main()
