#!/usr/bin/env python3
"""
Deterministic parser for Karpathy-pattern LLM wikis.

Detects the three-layer pattern (raw sources + wiki markdown + schema),
extracts structure from markdown files, resolves wikilinks, and derives
categories from index.md section headings.

Usage:
    python parse-knowledge-base.py <wiki-directory>

Output:
    Writes scan-manifest.json to <wiki-directory>/.beacon/intermediate/
"""

import json
import re
import sys
from pathlib import Path

# ---------------------------------------------------------------------------
# Regex patterns
# ---------------------------------------------------------------------------
WIKILINK_RE = re.compile(r"\[\[([^\]|]+)(?:\|([^\]]+))?\]\]")
FRONTMATTER_RE = re.compile(r"^---\s*\n(.*?)\n---\s*\n", re.DOTALL)
HEADING_RE = re.compile(r"^(#{1,6})\s+(.+)$", re.MULTILINE)

# Files that are part of wiki infrastructure, not content articles
INFRA_FILES = {"index.md", "log.md", "claude.md", "agents.md", "soul.md"}

_MAX_READ_BYTES = 50 * 1024 * 1024  # 50 MB safety cap


def _safe_read_text(path: Path) -> str:
    """Read a regular in-root file, rejecting symlinks and capping size."""
    if path.is_symlink():
        raise OSError(f"refusing to follow symlink: {path}")
    if not path.is_file():
        raise OSError(f"not a regular file: {path}")
    if path.stat().st_size > _MAX_READ_BYTES:
        raise OSError(f"file exceeds size cap: {path}")
    return path.read_text(encoding="utf-8", errors="replace")


# ---------------------------------------------------------------------------
# Detection: is this a Karpathy-pattern wiki?
# ---------------------------------------------------------------------------

def detect_format(root: Path) -> dict:
    """Detect if directory follows the Karpathy LLM wiki three-layer pattern."""
    signals = {
        "has_index": (root / "index.md").is_file() or (root / "wiki" / "index.md").is_file(),
        "has_log": (root / "log.md").is_file() or (root / "wiki" / "log.md").is_file(),
        "has_raw": (root / "raw").is_dir(),
        "has_schema": any(
            (root / f).is_file() or (root / "wiki" / f).is_file()
            for f in ["CLAUDE.md", "AGENTS.md"]
        ),
    }

    # Find the wiki root — could be the directory itself or a wiki/ subdirectory
    if (root / "wiki").is_dir():
        wiki_root = root / "wiki"
    else:
        wiki_root = root

    # Count markdown files in the wiki root
    md_files = list(wiki_root.rglob("*.md"))
    signals["md_count"] = len(md_files)
    signals["wiki_root"] = str(wiki_root)

    # Primary signal: has index.md + meaningful number of markdown files
    if signals["has_index"] and signals["md_count"] >= 3:
        signals["detected"] = True
        signals["format"] = "karpathy"
    else:
        signals["detected"] = False
        signals["format"] = "unknown"

    return signals


# ---------------------------------------------------------------------------
# Markdown extraction helpers
# ---------------------------------------------------------------------------

def extract_frontmatter(text: str) -> dict:
    """Extract YAML frontmatter as a simple key-value dict."""
    m = FRONTMATTER_RE.match(text)
    if not m:
        return {}
    fm = {}
    for line in m.group(1).split("\n"):
        if ":" in line:
            key, _, val = line.partition(":")
            fm[key.strip()] = val.strip().strip('"').strip("'")
    return fm


def extract_wikilinks(text: str) -> list[dict]:
    """Extract all [[target]] and [[target|display]] wikilinks."""
    links = []
    for m in WIKILINK_RE.finditer(text):
        links.append({
            "target": m.group(1).strip(),
            "display": m.group(2).strip() if m.group(2) else None,
        })
    return links


_HRULE_RE = re.compile(r"^[-*_]{3,}\s*$")


def _collect_paragraph(lines: list[str]) -> str:
    """Collect the first paragraph from the given lines.

    Skips leading blank lines, blockquotes, horizontal rules, and headings that
    precede the paragraph; stops at the first blank line or heading that follows
    collected content.
    """
    para: list[str] = []
    for raw in lines:
        s = raw.strip()
        if not s:
            if para:
                break  # Blank line ends the paragraph
            continue  # Skip leading blank lines
        if s.startswith(">") or _HRULE_RE.match(s):
            continue  # Skip blockquotes and horizontal rules
        if s.startswith("#"):
            if para:
                break  # Next heading ends the paragraph
            continue  # Skip headings before the paragraph
        para.append(s)
    return " ".join(para)


def _paragraph_after_h1(lines: list[str]) -> str:
    """Return the first non-empty paragraph that follows an H1 heading, else ''."""
    for i, line in enumerate(lines):
        if line.strip().startswith("# "):
            result = _collect_paragraph(lines[i + 1:])
            if result:
                return result
    return ""


def extract_first_paragraph(text: str) -> str:
    """Extract the first non-empty paragraph after frontmatter and H1."""
    stripped = FRONTMATTER_RE.sub("", text).strip()
    if not stripped:
        return ""
    lines = stripped.split("\n")

    # First paragraph after an H1, else fall back to the first paragraph overall.
    result = _paragraph_after_h1(lines) or _collect_paragraph(lines)
    if len(result) > 200:
        return result[:197] + "..."
    return result


def extract_h1(text: str) -> str:
    """Extract the first H1 heading."""
    for m in HEADING_RE.finditer(text):
        if len(m.group(1)) == 1:
            # Strip trailing wiki-style decorations like " — subtitle"
            return m.group(2).strip()
    return ""


# ---------------------------------------------------------------------------
# Index.md parsing — categories come from section headings
# ---------------------------------------------------------------------------

def parse_index(index_path: Path) -> list[dict]:
    """Parse index.md to extract categories from ## headings and their wikilinks."""
    if not index_path.is_file():
        return []
    text = index_path.read_text(encoding="utf-8", errors="replace")
    categories = []
    current_category = None

    for line in text.split("\n"):
        # Detect ## section heading
        sec_match = re.match(r"^##\s+(.+)$", line)
        if sec_match:
            current_category = {
                "name": sec_match.group(1).strip(),
                "articles": [],
            }
            categories.append(current_category)
            continue

        # Collect wikilinks under current section
        if current_category:
            for wl in WIKILINK_RE.finditer(line):
                current_category["articles"].append(wl.group(1).strip())

    return categories


# ---------------------------------------------------------------------------
# Log.md parsing — extract operation timeline
# ---------------------------------------------------------------------------

def parse_log(log_path: Path) -> list[dict]:
    """Parse log.md to extract chronological entries."""
    if not log_path.is_file():
        return []
    text = log_path.read_text(encoding="utf-8", errors="replace")
    entries = []
    log_entry_re = re.compile(
        r"^##\s+\[(\d{4}-\d{2}-\d{2})\]\s+(\w+)\s*\|\s*(.+)$", re.MULTILINE
    )
    for m in log_entry_re.finditer(text):
        entries.append({
            "date": m.group(1),
            "operation": m.group(2),
            "title": m.group(3).strip(),
        })
    return entries


# ---------------------------------------------------------------------------
# Main pipeline
# ---------------------------------------------------------------------------

def build_name_to_stem_map(wiki_root: Path) -> dict[str, str]:
    """Build a case-insensitive map from filename stem to relative stem path.

    Full relative paths always map uniquely. Bare basenames map only when
    unambiguous — duplicate basenames are removed so they don't silently
    resolve to the wrong page.
    """
    name_map: dict[str, str] = {}
    # Track which bare basenames appear more than once
    basename_counts: dict[str, int] = {}
    for md_file in wiki_root.rglob("*.md"):
        rel = md_file.relative_to(wiki_root)
        stem = rel.with_suffix("").as_posix()  # e.g., "decisions/decision-foo"
        basename = md_file.stem            # e.g., "decision-foo"
        # Full relative path always maps uniquely
        name_map[stem.lower()] = stem
        # Track basename for ambiguity detection
        key = basename.lower()
        basename_counts[key] = basename_counts.get(key, 0) + 1
        name_map[key] = stem

    # Remove ambiguous basename entries (appear more than once)
    for key, count in basename_counts.items():
        if count > 1 and key in name_map:
            del name_map[key]

    return name_map


def resolve_wikilink(target: str, name_map: dict[str, str], node_ids: set[str] | None = None) -> str | None:
    """Resolve a wikilink target to an article node ID.

    If node_ids is provided, only resolve to IDs that exist in the set.
    """
    key = target.lower().strip()
    # Skip targets that are clearly not page names (shell flags, etc.)
    if key.startswith("-"):
        return None
    stem = name_map.get(key)
    if stem:
        candidate = f"article:{stem}"
        # If we have a node set, verify the target exists
        if node_ids is not None and candidate not in node_ids:
            return None
        return candidate
    # Try without directory prefix
    for stored_key, stored_stem in name_map.items():
        if stored_key.endswith("/" + key) or stored_key == key:
            candidate = f"article:{stored_stem}"
            if node_ids is not None and candidate not in node_ids:
                return None
            return candidate
    return None


def _resolve_index_log_paths(wiki_root: Path, root: Path) -> tuple[Path, Path]:
    """Locate index.md and log.md, preferring the wiki root over the project root."""
    index_path = wiki_root / "index.md"
    if not index_path.is_file():
        index_path = root / "index.md"
    log_path = wiki_root / "log.md"
    if not log_path.is_file():
        log_path = root / "log.md"
    return index_path, log_path


def _build_category_lookup(categories: list[dict]) -> dict[str, str]:
    """Build a lowercased wikilink-target → category-name lookup."""
    category_lookup: dict[str, str] = {}
    for cat in categories:
        for article_target in cat["articles"]:
            category_lookup[article_target.lower()] = cat["name"]
    return category_lookup


def _is_root_infra(rel: Path) -> bool:
    """Return True for infra files at the wiki root level (not in subdirectories)."""
    return rel.parent == Path(".") and rel.name.lower() in INFRA_FILES


def _collect_article_ids(wiki_root: Path) -> set[str]:
    """Pre-compute article node IDs (for edge resolution validation)."""
    article_ids: set[str] = set()
    for md_file in sorted(wiki_root.rglob("*.md")):
        rel = md_file.relative_to(wiki_root)
        if _is_root_infra(rel):
            continue
        stem = rel.with_suffix("").as_posix()
        article_ids.add(f"article:{stem}")
    return article_ids


def _derive_category(basename: str, stem: str, category_lookup: dict[str, str]) -> str:
    """Derive an article's category from the index.md lookup (basename then stem)."""
    category = category_lookup.get(basename.lower(), "")
    if not category:
        category = category_lookup.get(stem.lower(), "")
    return category


def _derive_tags(category: str, rel: Path, frontmatter: dict) -> list[str]:
    """Derive a deduplicated, sorted tag list from category, directory, and frontmatter."""
    tag_set: set[str] = set()
    if category:
        tag_set.add(category.lower())
    if rel.parent != Path("."):
        tag_set.add(str(rel.parent))
    fm_tags = frontmatter.get("tags", "")
    if fm_tags:
        tag_set.update(t.strip() for t in fm_tags.split(",") if t.strip())
    return sorted(tag_set)


def _complexity_from_wikilinks(wl_count: int) -> str:
    """Classify article complexity from its wikilink density."""
    if wl_count > 15:
        return "complex"
    if wl_count > 5:
        return "moderate"
    return "simple"


def _build_article_node(md_file: Path, wiki_root: Path, category_lookup: dict[str, str]) -> dict:
    """Read a markdown file and build its article node."""
    rel = md_file.relative_to(wiki_root)
    stem = rel.with_suffix("").as_posix()
    basename = md_file.stem

    text = _safe_read_text(md_file)
    h1 = extract_h1(text)
    frontmatter = extract_frontmatter(text)
    wikilinks = extract_wikilinks(text)
    summary = extract_first_paragraph(text)

    category = _derive_category(basename, stem, category_lookup)
    tags = _derive_tags(category, rel, frontmatter)
    complexity = _complexity_from_wikilinks(len(wikilinks))

    return {
        "id": f"article:{stem}",
        "type": "article",
        "name": h1 or basename,
        "filePath": str(rel),
        "summary": summary or f"Wiki article: {h1 or basename}",
        "tags": tags,
        "complexity": complexity,
        "knowledgeMeta": {
            "wikilinks": [wl["target"] for wl in wikilinks],
            **({"category": category} if category else {}),
            "content": text[:3000],  # First 3000 chars for LLM analysis
        },
    }


def _build_article_edges(node: dict, rel: Path, name_map: dict[str, str],
                         article_ids: set[str], warnings: list, stats: dict) -> list[dict]:
    """Build related-edges from an article node's wikilinks, recording unresolved ones."""
    node_id = node["id"]
    edges = []
    for target in node["knowledgeMeta"]["wikilinks"]:
        target_id = resolve_wikilink(target, name_map, article_ids)
        if target_id and target_id != node_id:
            edges.append({
                "source": node_id,
                "target": target_id,
                "type": "related",
                "direction": "forward",
                "weight": 0.7,
            })
        elif not target_id:
            warnings.append(f"Unresolved wikilink: [[{target}]] in {rel}")
            stats["unresolved"] += 1
    return edges


def _build_articles(wiki_root: Path, name_map: dict[str, str], article_ids: set[str],
                    category_lookup: dict[str, str], stats: dict) -> tuple[list, list, list]:
    """Build all article nodes and their wikilink edges."""
    nodes, edges, warnings = [], [], []
    for md_file in sorted(wiki_root.rglob("*.md")):
        rel = md_file.relative_to(wiki_root)
        if _is_root_infra(rel):
            continue
        node = _build_article_node(md_file, wiki_root, category_lookup)
        nodes.append(node)
        stats["articles"] += 1
        stats["wikilinks"] += len(node["knowledgeMeta"]["wikilinks"])
        edges.extend(_build_article_edges(node, rel, name_map, article_ids, warnings, stats))
    return nodes, edges, warnings


def _build_topics(categories: list[dict], name_map: dict[str, str],
                 article_ids: set[str], stats: dict) -> tuple[list, list]:
    """Build topic nodes from index.md categories and their categorized_under edges."""
    nodes, edges = [], []
    for cat in categories:
        topic_id = f"topic:{cat['name'].lower().replace(' ', '-')}"
        nodes.append({
            "id": topic_id,
            "type": "topic",
            "name": cat["name"],
            "summary": f"Category from index: {cat['name']} ({len(cat['articles'])} articles)",
            "tags": ["category"],
            "complexity": "simple",
        })
        stats["topics"] += 1
        for article_target in cat["articles"]:
            article_id = resolve_wikilink(article_target, name_map, article_ids)
            if article_id:
                edges.append({
                    "source": article_id,
                    "target": topic_id,
                    "type": "categorized_under",
                    "direction": "forward",
                    "weight": 0.6,
                })
    return nodes, edges


def _build_sources(raw_root: Path, root: Path, stats: dict) -> list[dict]:
    """Build source nodes from files under raw/."""
    nodes = []
    if not raw_root.is_dir():
        return nodes
    for raw_file in sorted(raw_root.rglob("*")):
        if not raw_file.is_file() or raw_file.name.startswith("."):
            continue
        rel_raw = raw_file.relative_to(root)
        ext = raw_file.suffix.lower()
        size_kb = raw_file.stat().st_size / 1024
        source_id = f"source:{raw_file.relative_to(raw_root).with_suffix('')}"
        nodes.append({
            "id": source_id,
            "type": "source",
            "name": raw_file.name,
            "filePath": str(rel_raw),
            "summary": f"Raw source ({ext or 'unknown'}, {size_kb:.0f} KB)",
            "tags": ["raw", ext.lstrip(".") or "unknown"],
            "complexity": "simple",
        })
        stats["sources"] += 1
    return nodes


def _attach_backlinks(nodes: list[dict], edges: list[dict]) -> None:
    """Compute related-edge backlinks and attach them to article nodes in place."""
    backlink_map: dict[str, list[str]] = {}
    for edge in edges:
        if edge["type"] == "related":
            backlink_map.setdefault(edge["target"], []).append(edge["source"])
    for node in nodes:
        if node["type"] == "article" and "knowledgeMeta" in node:
            node["knowledgeMeta"]["backlinks"] = backlink_map.get(node["id"], [])


def _dedupe_edges(edges: list[dict]) -> list[dict]:
    """Remove duplicate edges by (source, target, type), preserving order."""
    seen_edges: set[tuple[str, str, str]] = set()
    deduped_edges = []
    for edge in edges:
        key = (edge["source"], edge["target"], edge["type"])
        if key not in seen_edges:
            seen_edges.add(key)
            deduped_edges.append(edge)
    return deduped_edges


def parse_wiki(root: Path) -> dict:
    """Parse a Karpathy-pattern wiki and produce the scan manifest."""
    detection = detect_format(root)
    if not detection["detected"]:
        print(json.dumps({"error": "Not a Karpathy-pattern wiki", "detection": detection}),
              file=sys.stderr)
        sys.exit(1)

    wiki_root = Path(detection["wiki_root"])
    raw_root = root / "raw"

    name_map = build_name_to_stem_map(wiki_root)
    index_path, log_path = _resolve_index_log_paths(wiki_root, root)

    categories = parse_index(index_path)
    log_entries = parse_log(log_path)
    category_lookup = _build_category_lookup(categories)
    article_ids = _collect_article_ids(wiki_root)

    stats = {"articles": 0, "sources": 0, "topics": 0, "wikilinks": 0, "unresolved": 0}

    article_nodes, edges, warnings = _build_articles(
        wiki_root, name_map, article_ids, category_lookup, stats)
    topic_nodes, topic_edges = _build_topics(categories, name_map, article_ids, stats)
    source_nodes = _build_sources(raw_root, root, stats)

    nodes = article_nodes + topic_nodes + source_nodes
    edges = edges + topic_edges

    _attach_backlinks(nodes, edges)
    deduped_edges = _dedupe_edges(edges)

    return {
        "format": "karpathy",
        "stats": stats,
        "categories": [{"name": c["name"], "count": len(c["articles"])} for c in categories],
        "logEntries": len(log_entries),
        "nodes": nodes,
        "edges": deduped_edges,
        "warnings": warnings[:50],  # Cap warnings
    }


def main() -> None:
    if len(sys.argv) < 2:
        print("Usage: parse-knowledge-base.py <wiki-directory>", file=sys.stderr)
        sys.exit(1)

    root = Path(sys.argv[1]).resolve()
    if not root.is_dir():
        print(f"Error: {root} is not a directory", file=sys.stderr)
        sys.exit(1)

    manifest = parse_wiki(root)

    # Write output
    out_dir = root / ".beacon" / "intermediate"
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / "scan-manifest.json"
    out_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")

    # Report to stderr
    s = manifest["stats"]
    print(f"[parse] Karpathy wiki: {s['articles']} articles, {s['sources']} sources, "
          f"{s['topics']} topics, {s['wikilinks']} wikilinks "
          f"({s['unresolved']} unresolved)", file=sys.stderr)
    print(f"[parse] Output: {out_path}", file=sys.stderr)


if __name__ == "__main__":
    main()
