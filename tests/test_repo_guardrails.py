from __future__ import annotations

import ast
import re
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_ROOT = REPO_ROOT / "src" / "trivae"
TESTS_ROOT = REPO_ROOT / "tests"

NEW_MODULE_LINE_LIMIT = 500

# Ratchet ceilings for existing modules already above NEW_MODULE_LINE_LIMIT.
# 501-600 line modules are capped at 600; >600 line modules allow minor fixes
# (+30 lines headroom) while blocking new standalone features from being added.
LEGACY_MODULE_LINE_LIMITS: dict[str, int] = {
    "src/trivae/query/runtime/openai_adapter.py": 1179,
    "src/trivae/bootstrap/application.py": 1166,
    "src/trivae/query/streaming.py": 1034,
    "src/trivae/query/runtime/openai_tools.py": 1018,
    "src/trivae/data/storage/sqlite_read.py": 971,
    "src/trivae/evaluation/contracts.py": 946,
    "src/trivae/retrieval/semantic/index.py": 909,
    "src/trivae/evaluation/capability_judge.py": 873,
    "src/trivae/data/storage/sqlite.py": 849,
    "src/trivae/retrieval/structured.py": 814,
    "src/trivae/auth/chatgpt.py": 707,
    "src/trivae/query/orchestrator.py": 700,
    "src/trivae/retrieval/semantic/contracts.py": 675,
    "src/trivae/capabilities/tools.py": 652,
    "src/trivae/evaluation/checks.py": 644,
    "src/trivae/conversation/sqlite.py": 600,
    "src/trivae/query/runtime/chatgpt_responses.py": 600,
    "src/trivae/observability/collector.py": 600,
    "src/trivae/capabilities/contracts.py": 600,
    "src/trivae/data/storage/sqlite_read_helpers.py": 600,
    "src/trivae/observability/transcript.py": 600,
    "src/trivae/retrieval/semantic/builder.py": 600,
    "src/trivae/query/planner.py": 600,
    "src/trivae/query/evidence/finalization.py": 600,
}

MARKDOWN_LINK_RE = re.compile(r"\[[^\]]*\]\(([^)]+)\)")


def _active_markdown_files() -> list[Path]:
    files = [
        REPO_ROOT / "README.md",
        REPO_ROOT / "AGENTS.md",
        REPO_ROOT / "REVIEW.md",
    ]
    for directory in ("docs", "evaluation", "scripts", ".agents"):
        root = REPO_ROOT / directory
        if root.exists():
            files.extend(sorted(root.rglob("*.md")))
    return [path for path in files if path.is_file()]


class RepoGuardrailsTests(unittest.TestCase):
    def test_production_modules_respect_line_limits(self) -> None:
        violations: list[str] = []
        existing_paths: set[str] = set()

        for path in sorted(SRC_ROOT.rglob("*.py")):
            rel = path.relative_to(REPO_ROOT).as_posix()
            existing_paths.add(rel)
            line_count = len(path.read_text(encoding="utf-8").splitlines())
            limit = LEGACY_MODULE_LINE_LIMITS.get(rel, NEW_MODULE_LINE_LIMIT)
            if line_count > limit:
                violations.append(f"{rel}: {line_count} lines > limit {limit}")

        stale_exemptions = sorted(set(LEGACY_MODULE_LINE_LIMITS) - existing_paths)
        self.assertEqual(stale_exemptions, [], f"Remove deleted files from LEGACY_MODULE_LINE_LIMITS: {stale_exemptions}")
        self.assertEqual(violations, [], "Production module size guardrail failed:\n" + "\n".join(violations))

    def test_no_testcase_subclass_inheritance_across_tests(self) -> None:
        class_defs: list[tuple[str, int, str, list[str]]] = []
        for path in sorted(TESTS_ROOT.rglob("*.py")):
            rel = path.relative_to(REPO_ROOT).as_posix()
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=rel)
            for node in ast.walk(tree):
                if not isinstance(node, ast.ClassDef):
                    continue
                bases: list[str] = []
                for base in node.bases:
                    if isinstance(base, ast.Name):
                        bases.append(base.id)
                    elif isinstance(base, ast.Attribute) and isinstance(base.value, ast.Name):
                        bases.append(f"{base.value.id}.{base.attr}")
                class_defs.append((rel, node.lineno, node.name, bases))

        testcase_classes: set[str] = set()
        changed = True
        while changed:
            changed = False
            for _, _, name, bases in class_defs:
                if name in testcase_classes:
                    continue
                if any(b in ("TestCase", "unittest.TestCase") or b in testcase_classes for b in bases):
                    testcase_classes.add(name)
                    changed = True

        violations = [
            f"{rel}:{lineno} {name} inherits TestCase subclass {parent}"
            for rel, lineno, name, bases in class_defs
            for parent in bases
            if parent in testcase_classes
        ]
        self.assertEqual(
            violations,
            [],
            "Use pure mixins instead of subclassing another unittest.TestCase:\n" + "\n".join(violations),
        )

    def test_active_markdown_links_resolve(self) -> None:
        broken: list[str] = []
        for path in _active_markdown_files():
            rel = path.relative_to(REPO_ROOT).as_posix()
            in_fence = False
            for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                if line.strip().startswith("```"):
                    in_fence = not in_fence
                    continue
                if in_fence:
                    continue
                for match in MARKDOWN_LINK_RE.finditer(line):
                    target = match.group(1).strip()
                    if target.startswith(("http://", "https://", "mailto:", "#")):
                        continue
                    path_part = target.split("#", 1)[0]
                    if not path_part:
                        continue
                    if not (path.parent / path_part).resolve().exists():
                        broken.append(f"{rel}:{lineno} -> {target}")

        self.assertEqual(broken, [], "Broken relative links in active docs:\n" + "\n".join(broken))


if __name__ == "__main__":
    unittest.main()
