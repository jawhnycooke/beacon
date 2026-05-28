#!/usr/bin/env python3
"""
_test_path_candidates.py — Test-file path classification and candidate generation.

Extracted from the tested_by linker so neither module trips the god-file
threshold. Owns the language-aware conventions for deciding whether a path
is a test (`is_test_path`) and, given a test path, which production paths it
might cover (`production_candidates`). The linker engine in
`_tested_by_linker.py` imports both.
"""

import os


# ── Configuration ─────────────────────────────────────────────────────────

# JS/TS family: a `.test.ts` file may be testing a `.ts`, `.tsx`, `.js`, etc.
# We try each candidate extension in priority order.
_JS_TS_EXTS: tuple[str, ...] = (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".vue")
_JS_TS_TEST_EXTS: frozenset[str] = frozenset(_JS_TS_EXTS)

# Mirrored production roots — when a test sits under `tests/`, it might be
# mirroring `src/`, `app/`, `lib/`, or the project root.
_MIRROR_PRODUCTION_ROOTS: tuple[str, ...] = ("src", "app", "lib", "")

# Per-extension test-name patterns: ext → (prefix_patterns, suffix_patterns).
# A basename qualifies as a test if its stem starts with any prefix or ends
# with any suffix listed for its extension. JS/TS family is handled separately
# because its `.test`/`.spec` infix sits on the *stem* of a double-extension
# basename (e.g. `foo.test.ts` has ext `.ts`, stem `foo.test`).
_TEST_NAME_PATTERNS: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {
    ".go": ((), ("_test",)),
    ".py": (("test_",), ("_test",)),
    ".java": ((), ("Test", "Tests", "IT")),
    ".kt": ((), ("Test", "Tests")),
    ".cs": ((), ("Test", "Tests")),
    ".c": (("test_",), ("_test",)),
    ".cpp": (("test_",), ("_test",)),
    ".cc": (("test_",), ("_test",)),
}


# ── Path helpers ──────────────────────────────────────────────────────────

def _path_segments(path: str) -> list[str]:
    """Split a relative POSIX-style path into segments (ignoring empties)."""
    return [seg for seg in path.split("/") if seg]


def _basename(path: str) -> str:
    return path.rsplit("/", 1)[-1] if "/" in path else path


def is_test_path(path: str) -> bool:
    """Return True if `path` looks like a test file by basename convention.

    Files inside `tests/`, `__tests__/`, `test/`, or `spec/` directories that
    do NOT carry a recognized test extension are treated as helpers/fixtures
    and classified as non-test (so `__tests__/helpers.ts` is not a test).
    """
    stem, ext = os.path.splitext(_basename(path))

    # JS/TS family: the test marker is an infix on the stem (foo.test.ts has
    # stem "foo.test", ext ".ts"), not a prefix/suffix on the stem itself.
    if ext in _JS_TS_TEST_EXTS:
        return stem.endswith(".test") or stem.endswith(".spec")

    patterns = _TEST_NAME_PATTERNS.get(ext)
    if patterns is None:
        return False
    prefixes, suffixes = patterns
    return any(stem.startswith(p) for p in prefixes) or any(
        stem.endswith(s) for s in suffixes
    )


def _strip_test_infix(stem: str) -> str | None:
    """For a JS/TS-family stem like `foo.test` or `foo.spec`, strip the
    trailing `.test` / `.spec`. Returns None if no infix is present."""
    for infix in (".test", ".spec"):
        if stem.endswith(infix):
            return stem[: -len(infix)]
    return None


def _join(dir_path: str, name: str) -> str:
    """Join a (possibly empty) directory path to a basename with a single
    slash, dropping the slash entirely when there is no directory."""
    return f"{dir_path}/{name}" if dir_path else name


def _add_unique(out: list[str], path: str) -> None:
    """Append `path` to `out` unless it is empty or already present."""
    if path and path not in out:
        out.append(path)


# ── Path-convention candidate generation ──────────────────────────────────

def _js_ts_sibling_candidates(dir_path: str, base_stem: str) -> list[str]:
    """Build sibling candidates for a JS/TS family base stem.

    `dir_path` is the parent dir (no trailing slash, may be empty).
    `base_stem` is the stem with the test infix already stripped.
    """
    return [_join(dir_path, f"{base_stem}{e}") for e in _JS_TS_EXTS]


def _candidates_js_ts(
    candidates: list[str], stem: str, ext: str, dir_path: str, dir_segs: list[str]
) -> None:
    """Append JS/TS-family production candidates (sibling, subdir walk-out,
    mirrored-tree). See `production_candidates` for ordering rationale."""
    base_stem = _strip_test_infix(stem)
    if base_stem is None:
        return

    # 1. Sibling de-infix: prefer the same extension as the test, then
    # the rest of the family.
    _add_unique(candidates, _join(dir_path, f"{base_stem}{ext}"))
    for c in _js_ts_sibling_candidates(dir_path, base_stem):
        _add_unique(candidates, c)

    # 2. Walk out of test-segregating subdir — drop the trailing
    # __tests__/test/spec/tests segment. Some JS/TS projects use
    # `<dir>/test/foo.spec.ts` or `<dir>/spec/foo.spec.ts` instead of
    # the more idiomatic `__tests__/`; treat them the same.
    if dir_segs and dir_segs[-1] in ("__tests__", "test", "spec", "tests"):
        parent_dir = "/".join(dir_segs[:-1])
        _add_unique(candidates, _join(parent_dir, f"{base_stem}{ext}"))
        for c in _js_ts_sibling_candidates(parent_dir, base_stem):
            _add_unique(candidates, c)

    # 3. Mirrored tree: tests/foo/X.test.ts → src/foo/X.ts (and
    # variants for app/lib/<root>).
    if dir_segs and dir_segs[0] in ("tests", "test", "__tests__"):
        tail_path = "/".join(dir_segs[1:])
        for root in _MIRROR_PRODUCTION_ROOTS:
            new_dir = "/".join(p for p in (root, tail_path) if p)
            _add_unique(candidates, _join(new_dir, f"{base_stem}{ext}"))
            for c in _js_ts_sibling_candidates(new_dir, base_stem):
                _add_unique(candidates, c)


def _candidates_python(
    candidates: list[str], stem: str, dir_path: str, dir_segs: list[str]
) -> None:
    """Append Python production candidates (sibling, in-package tests/ walk-out,
    mirrored-tree)."""
    if stem.startswith("test_"):
        base_stem = stem[len("test_"):]
    else:
        base_stem = stem[: -len("_test")]

    # Sibling
    _add_unique(candidates, _join(dir_path, f"{base_stem}.py"))

    # Walk out of an in-package tests/ or test/ directory:
    # `mypkg/tests/test_bar.py` → `mypkg/bar.py`. Common in Django apps
    # and any project that colocates tests with the package they cover.
    if dir_segs and dir_segs[-1] in ("tests", "test"):
        parent_dir = "/".join(dir_segs[:-1])
        _add_unique(candidates, _join(parent_dir, f"{base_stem}.py"))

    # Mirrored: tests/foo/test_bar.py → src/foo/bar.py (and variants)
    if dir_segs and dir_segs[0] in ("tests", "test"):
        tail_path = "/".join(dir_segs[1:])
        for root in _MIRROR_PRODUCTION_ROOTS:
            new_dir = "/".join(p for p in (root, tail_path) if p)
            _add_unique(candidates, _join(new_dir, f"{base_stem}.py"))


def _candidates_jvm(
    candidates: list[str],
    stem: str,
    ext: str,
    src_lang: str,
    suffixes: tuple[str, ...],
    dir_path: str,
    dir_segs: list[str],
) -> None:
    """Append Java/Kotlin production candidates: Maven/Gradle
    `src/test/<lang>/...` → `src/main/<lang>/...` swap, then sibling fallback."""
    for suffix in suffixes:
        if not stem.endswith(suffix):
            continue
        base_stem = stem[: -len(suffix)]
        if (
            len(dir_segs) >= 3
            and dir_segs[0] == "src"
            and dir_segs[1] == "test"
            and dir_segs[2] == src_lang
        ):
            new_dir = "/".join(["src", "main", src_lang] + list(dir_segs[3:]))
            _add_unique(candidates, f"{new_dir}/{base_stem}{ext}")
        _add_unique(candidates, _join(dir_path, f"{base_stem}{ext}"))
        break


def _candidates_csharp_tests_dir(
    candidates: list[str], base_stem: str, dir_segs: list[str]
) -> None:
    """Append C# candidates from walking out of an in-service `tests/` dir and
    mirroring through the sibling `src/` subtree."""
    tests_idx = None
    for i in range(len(dir_segs) - 1, -1, -1):
        if dir_segs[i].lower() in ("tests", "test"):
            tests_idx = i
            break
    if tests_idx is None:
        return
    parent_segs = dir_segs[:tests_idx]
    tail_segs = dir_segs[tests_idx + 1 :]
    parent_dir = "/".join(parent_segs)
    # `<parent>/<base_stem>.cs` (drop `tests/` entirely).
    _add_unique(candidates, _join(parent_dir, f"{base_stem}.cs"))
    # `<parent>/src/<tail>/<base_stem>.cs` (mirror through src/).
    src_dir = "/".join([*parent_segs, "src", *tail_segs])
    _add_unique(candidates, _join(src_dir, f"{base_stem}.cs"))


def _candidates_csharp(
    candidates: list[str], stem: str, dir_path: str, dir_segs: list[str]
) -> None:
    """Append C# production candidates (sibling, in-service tests/ walk-out,
    `.NET` sibling-project mirror)."""
    for suffix in ("Tests", "Test"):
        if not stem.endswith(suffix):
            continue
        base_stem = stem[: -len(suffix)]
        # Sibling fallback (e.g. `Foo.Tests/BarTests.cs` ↔ same dir
        # is rare but cheap to try).
        _add_unique(candidates, _join(dir_path, f"{base_stem}.cs"))

        # Walk out of an in-service `tests/` directory and search
        # the sibling `src/` subtree. Handles layouts like
        # `src/<svc>/tests/BarTests.cs` ↔ `src/<svc>/src/.../Bar.cs`
        # (microservices-demo cartservice) and bare
        # `<proj>/tests/BarTests.cs` ↔ `<proj>/src/Bar.cs`.
        _candidates_csharp_tests_dir(candidates, base_stem, dir_segs)

        # `.NET`-style sibling-project mirror: `My.App.Tests/...` ↔
        # `My.App/...`. The test project's top dir typically ends in
        # `.Tests`. Strip it and try the same tail under the sibling.
        if dir_segs:
            top = dir_segs[0]
            if top.endswith(".Tests") or top.endswith(".Test"):
                sibling = top[: -len(".Tests")] if top.endswith(".Tests") else top[: -len(".Test")]
                if sibling:
                    mirror_dir = "/".join([sibling, *dir_segs[1:]])
                    _add_unique(candidates, _join(mirror_dir, f"{base_stem}.cs"))
        break


def _candidates_c_family(
    candidates: list[str], stem: str, ext: str, dir_path: str
) -> None:
    """Append C/C++ sibling production candidate (`test_x`/`x_test` → `x`)."""
    if stem.startswith("test_"):
        base_stem = stem[len("test_"):]
    elif stem.endswith("_test"):
        base_stem = stem[: -len("_test")]
    else:
        return
    _add_unique(candidates, _join(dir_path, f"{base_stem}{ext}"))


def production_candidates(test_path: str) -> list[str]:
    """For a test file path, return ordered candidate production paths.

    The returned list is in priority order (sibling first, then `__tests__`
    walk-out, then mirrored-tree variants). Duplicates are removed while
    preserving order. Caller should pick the first candidate that resolves
    to a known production node.
    """
    stem, ext = os.path.splitext(_basename(test_path))
    segs = _path_segments(test_path)
    dir_segs = segs[:-1]
    dir_path = "/".join(dir_segs)

    candidates: list[str] = []

    if ext in _JS_TS_TEST_EXTS:
        _candidates_js_ts(candidates, stem, ext, dir_path, dir_segs)
    elif ext == ".go" and stem.endswith("_test"):
        base_stem = stem[: -len("_test")]
        _add_unique(candidates, _join(dir_path, f"{base_stem}.go"))
    elif ext == ".py" and (stem.startswith("test_") or stem.endswith("_test")):
        _candidates_python(candidates, stem, dir_path, dir_segs)
    elif ext == ".java":
        _candidates_jvm(candidates, stem, ".java", "java", ("Tests", "Test", "IT"), dir_path, dir_segs)
    elif ext == ".kt":
        _candidates_jvm(candidates, stem, ".kt", "kotlin", ("Tests", "Test"), dir_path, dir_segs)
    elif ext == ".cs":
        _candidates_csharp(candidates, stem, dir_path, dir_segs)
    elif ext in {".c", ".cpp", ".cc"}:
        _candidates_c_family(candidates, stem, ext, dir_path)

    return candidates
