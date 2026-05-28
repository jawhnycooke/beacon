#!/usr/bin/env python3
"""
_tested_by_linker.py — Deterministic `tested_by` edge linker.

Extracted from merge-batch-graphs.py to keep that file focused on the
merge/normalize pipeline. Owns the two-pass linker that pairs test files to
the production files they cover. Path classification and path-convention
candidate generation live in the sibling `_test_path_candidates.py`.

Two-pass linker. Both passes produce canonical `production → test` edges.

  Pass 1 — preserve LLM semantics, fix direction.
    The LLM sees the relationship only when analyzing a *test* file
    (production files don't import their tests), so its emitted direction
    is systematically wrong: source = the file it was analyzing = a test.
    We do NOT strip these edges — the *pairing* is real evidence (the LLM
    saw an import / using / same-package call). We just flip direction
    when source is test + target is production. Edges that are
    semantically broken (test↔test, production↔production, orphan endpoints)
    are dropped.

  Pass 2 — supplement with path-convention pairings.
    For test files the LLM didn't link to anything, fall back to filename
    conventions (sibling `_test.go`, JS/TS `__tests__/`, Maven `src/test/`,
    etc.) to find a production counterpart. Pairs already covered by
    Pass 1 are skipped.

Why this beats strip-and-rederive: real projects often violate the
linker's naming conventions (one Go `_test.go` covering several `.go`
files in the same package, .NET `<svc>/tests/X.cs` against
`<svc>/src/Y/X.cs`). Stripping LLM edges drops that real-world coverage
signal entirely. Swapping preserves it.
"""

from typing import Any

from _test_path_candidates import is_test_path, production_candidates


def _num(v: Any) -> float:
    """Coerce a value to float for safe comparison (handles string weights)."""
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


# ── Linker engine ──────────────────────────────────────────────────────────

def _file_node_path(node: dict[str, Any]) -> str | None:
    """Return the relative project path for a `file:`-prefixed node, else None."""
    nid = node.get("id", "")
    if not isinstance(nid, str) or not nid.startswith("file:"):
        return None
    fp = node.get("filePath")
    if isinstance(fp, str) and fp:
        return fp
    return nid[len("file:"):]


def _swap_tested_by_in_place(
    edge: dict[str, Any], original_src: str, original_tgt: str
) -> None:
    """Flip an inverted `tested_by` edge so source becomes production and
    target becomes the test file. Mutates `edge` in place; appends a
    `[direction corrected]` audit marker to `description`.
    """
    edge["source"] = original_tgt
    edge["target"] = original_src
    edge["direction"] = "forward"
    prev = edge.get("description")
    edge["description"] = (
        "Direction corrected (was test → production)"
        if not prev
        else f"{prev} [direction corrected]"
    )


def _ensure_tested_tag(node: dict[str, Any]) -> bool:
    """Append "tested" to `node["tags"]`, coercing malformed `tags` to a
    fresh list. Returns True if the tag was newly added.

    `tags` from raw LLM batch JSON may be missing, None, a string, or
    another non-list value — the TypeScript autoFixGraph normalizer that
    handles this runs downstream of this script, so we defend here.
    """
    tags = node.get("tags")
    if not isinstance(tags, list):
        tags = []
        node["tags"] = tags
    if "tested" in tags:
        return False
    tags.append("tested")
    return True


def _index_file_nodes(
    nodes_by_id: dict[str, dict[str, Any]],
) -> tuple[
    dict[str, dict[str, Any]],
    dict[str, str],
    list[tuple[str, dict[str, Any]]],
]:
    """Index file nodes by relative path and classify each as test/production.

    Returns (file_paths_to_nodes, node_id_to_classification, test_nodes).
    `node_id_to_classification` maps id → "test" | "prod" — used both to
    validate edge endpoints and to drive path-convention candidate matching.
    """
    file_paths_to_nodes: dict[str, dict[str, Any]] = {}
    node_id_to_classification: dict[str, str] = {}
    test_nodes: list[tuple[str, dict[str, Any]]] = []
    for node in nodes_by_id.values():
        path = _file_node_path(node)
        if path is None:
            continue
        file_paths_to_nodes[path] = node
        if is_test_path(path):
            node_id_to_classification[node["id"]] = "test"
            test_nodes.append((path, node))
        else:
            node_id_to_classification[node["id"]] = "prod"
    return file_paths_to_nodes, node_id_to_classification, test_nodes


def _classify_tested_by_edge(
    edge: dict[str, Any], classification: dict[str, str]
) -> tuple[tuple[str, str], str, str, bool] | None:
    """Classify a `tested_by` edge's endpoints.

    Returns (pair, src, tgt, needs_swap) where pair is (production_id,
    test_id) and src/tgt are the edge's raw endpoints, or None when the edge
    has no recoverable meaning (orphan, test↔test, prod↔prod, non-file
    endpoint) and should be dropped.
    """
    src = edge.get("source", "")
    tgt = edge.get("target", "")
    classes = (classification.get(src), classification.get(tgt))
    if classes == ("prod", "test"):
        return (src, tgt), src, tgt, False
    if classes == ("test", "prod"):
        return (tgt, src), src, tgt, True
    return None


def _link_pass1(
    edges: list[dict[str, Any]],
    classification: dict[str, str],
    covered: set[tuple[str, str]],
) -> tuple[int, int]:
    """Pass 1: walk existing tested_by edges in place, canonicalizing or
    dropping. Keep canonical (production → test) edges; flip inverted ones;
    drop semantically broken edges and weight-losing duplicates.

    Mutates `edges` (compacts, swaps) and `covered` (records kept pairs).
    Returns (dropped, swapped).
    """
    # `pair_to_idx` maps each kept pair to its slot in the compacted edges
    # list, so a duplicate that arrives later with a higher weight can replace
    # the earlier slot in place (mirrors Step 6's `weight > existing.weight`
    # rule — without this, a 0.3-weight edge from batch 1 would silently
    # outrank a 0.9-weight edge from batch 2 because Step 6 only ever sees one
    # of them). `swapped_pairs` records which surviving pairs came from a
    # flipped edge, so the `swapped` counter reflects the FINAL output and
    # doesn't double-count work done on edges that were later replaced.
    pair_to_idx: dict[tuple[str, str], int] = {}
    swapped_pairs: set[tuple[str, str]] = set()
    dropped = 0
    write_idx = 0
    for edge in edges:
        if edge.get("type") != "tested_by":
            edges[write_idx] = edge
            write_idx += 1
            continue

        classified = _classify_tested_by_edge(edge, classification)
        if classified is None:
            dropped += 1
            continue
        pair, src, tgt, needs_swap = classified

        if pair in covered:
            existing_idx = pair_to_idx[pair]
            if _resolve_pass1_duplicate(
                edge, edges[existing_idx], pair, needs_swap, swapped_pairs
            ):
                edges[existing_idx] = edge
            dropped += 1
            continue

        if needs_swap:
            _swap_tested_by_in_place(edge, src, tgt)
            swapped_pairs.add(pair)
        covered.add(pair)
        pair_to_idx[pair] = write_idx
        edges[write_idx] = edge
        write_idx += 1
    del edges[write_idx:]
    return dropped, len(swapped_pairs)


def _resolve_pass1_duplicate(
    edge: dict[str, Any],
    existing: dict[str, Any],
    pair: tuple[str, str],
    needs_swap: bool,
    swapped_pairs: set[tuple[str, str]],
) -> bool:
    """Resolve a duplicate (production, test) pair in Pass 1: keep the
    heavier-weight edge (mirrors the weight-aware dedup in Step 6, which can't
    help here because only one of the duplicates would reach it). Applies the
    swap (or not) only on the survivor, so we never spend cycles canonicalizing
    an edge we're about to drop.

    Returns True if `edge` should replace `existing` in the kept slot.
    """
    if _num(edge.get("weight", 0)) <= _num(existing.get("weight", 0)):
        # Existing is heavier or equal — keep it, drop the new edge.
        return False
    if needs_swap:
        # `pair` is (prod_id, test_id); the inverted edge's original source is
        # the test and target the production, i.e. (pair[1], pair[0]).
        _swap_tested_by_in_place(edge, pair[1], pair[0])
        swapped_pairs.add(pair)
    else:
        # Replacement is canonical — if the previous winner came
        # from a swap, the surviving slot is no longer a swap.
        swapped_pairs.discard(pair)
    return True


def _link_pass2(
    edges: list[dict[str, Any]],
    test_nodes: list[tuple[str, dict[str, Any]]],
    file_paths_to_nodes: dict[str, dict[str, Any]],
    covered: set[tuple[str, str]],
) -> int:
    """Pass 2: path-convention supplement for tests not yet paired by Pass 1.

    For every test file not in `covered`, walk path-convention candidates and
    append a fresh `production → test` edge for the first match. Mutates
    `edges` and `covered`. Returns the count of supplemental edges added.
    """
    paired_test_ids = {test_id for (_prod_id, test_id) in covered}
    added = 0
    for test_path, test_node in test_nodes:
        if test_node["id"] in paired_test_ids:
            continue
        if _supplement_test_edge(
            edges, test_path, test_node, file_paths_to_nodes, covered
        ):
            added += 1
    return added


def _supplement_test_edge(
    edges: list[dict[str, Any]],
    test_path: str,
    test_node: dict[str, Any],
    file_paths_to_nodes: dict[str, dict[str, Any]],
    covered: set[tuple[str, str]],
) -> bool:
    """Append a path-convention `production → test` edge for the first
    candidate that resolves to a known production node. Mutates `edges` and
    `covered`. Returns True if an edge was added.
    """
    for cand_path in production_candidates(test_path):
        prod_node = file_paths_to_nodes.get(cand_path)
        if prod_node is None:
            continue
        if is_test_path(cand_path):
            # Don't link a test to another test even if naming aligns.
            continue
        pair = (prod_node["id"], test_node["id"])
        if pair in covered:
            continue
        edges.append({
            "source": prod_node["id"],
            "target": test_node["id"],
            "type": "tested_by",
            "direction": "forward",
            "weight": 0.5,
            "description": "Path-based pairing (deterministic)",
        })
        covered.add(pair)
        return True
    return False


def _tag_production_nodes(
    nodes_by_id: dict[str, dict[str, Any]],
    covered: set[tuple[str, str]],
) -> int:
    """Tag every production node that ended up sourcing a tested_by edge
    (covers Pass 1 canonical + swapped + Pass 2 supplements in one place).
    Returns the count of nodes newly tagged "tested".
    """
    tagged = 0
    for prod_id, _ in covered:
        prod_node = nodes_by_id.get(prod_id)
        if prod_node is None:
            continue
        if _ensure_tested_tag(prod_node):
            tagged += 1
    return tagged


def link_tests(
    nodes_by_id: dict[str, dict[str, Any]],
    edges: list[dict[str, Any]],
) -> tuple[int, int, int, int]:
    """Canonicalize `tested_by` edges and link unmatched test files.

    Two passes (see the module docstring for the rationale):

      1. Walk every existing `tested_by` edge. Keep canonical
         (production → test) edges as-is. Flip inverted (test → production)
         edges so the swap preserves the LLM's pairing evidence with the
         right direction. Drop edges that don't classify cleanly as
         file ↔ file or where one endpoint is missing — they have no
         recoverable meaning.
      2. For every test file not yet paired by Pass 1, walk path-convention
         candidates and emit a fresh `production → test` edge for the first
         match.

    Tagging happens once per production node that ends up on the source
    side of any `tested_by` edge (canonical, swapped, or supplemented).

    Mutates `nodes_by_id` (adds "tested" tag) and `edges` (rewrites
    in place: drops semantically broken edges, swaps inverted ones, appends
    supplements).

    Returns (added, dropped, tagged, swapped):
      added:   path-convention supplemental edges appended in Pass 2
      dropped: pre-existing `tested_by` edges removed (unsalvageable)
      tagged:  production nodes newly tagged "tested"
      swapped: pre-existing `tested_by` edges flipped (test → production
               became production → test)
    """
    file_paths_to_nodes, classification, test_nodes = _index_file_nodes(nodes_by_id)

    # `covered` tracks (production_id, test_id) pairs that have a kept edge —
    # used to deduplicate within Pass 1 and suppress duplicate supplements in
    # Pass 2.
    covered: set[tuple[str, str]] = set()
    dropped, swapped = _link_pass1(edges, classification, covered)
    added = _link_pass2(edges, test_nodes, file_paths_to_nodes, covered)
    tagged = _tag_production_nodes(nodes_by_id, covered)

    return added, dropped, tagged, swapped
