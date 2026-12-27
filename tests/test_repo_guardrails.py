from __future__ import annotations

import ast
import re
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_ROOT = REPO_ROOT / "src" / "trivae"
WEB_SRC_ROOT = REPO_ROOT / "web" / "src"
TESTS_ROOT = REPO_ROOT / "tests"

NEW_MODULE_LINE_LIMIT = 500
WEB_EXTENSIONS: tuple[str, ...] = (".ts", ".tsx", ".vue", ".js", ".jsx")

LEGACY_MODULE_LINE_LIMITS: dict[str, int] = {
    "src/trivae/query/runtime/openai_adapter.py": 821,
    "src/trivae/bootstrap/application.py": 1074,
    "src/trivae/query/runtime/openai_tools.py": 961,
    "src/trivae/data/storage/sqlite_read.py": 872,
    "src/trivae/evaluation/contracts.py": 868,
    "src/trivae/retrieval/semantic/index.py": 797,
    "src/trivae/evaluation/capability_judge.py": 831,
    "src/trivae/data/storage/sqlite.py": 765,
    "src/trivae/retrieval/structured.py": 712,
    "src/trivae/auth/chatgpt.py": 658,
    "src/trivae/retrieval/semantic/contracts.py": 571,
    "src/trivae/capabilities/tools.py": 626,
    "src/trivae/evaluation/checks.py": 576,
    "src/trivae/query/runtime/chatgpt_responses.py": 514,
    "src/trivae/observability/collector.py": 557,
    "src/trivae/capabilities/contracts.py": 573,
    "src/trivae/data/storage/sqlite_read_helpers.py": 514,
    "src/trivae/retrieval/semantic/builder.py": 506,
    "src/trivae/query/evidence/finalization.py": 565,
    "web/src/App.vue": 769,
    "web/src/components/admin/AdminGroupRow.vue": 520,
    "web/src/components/admin/AdminModelsTab.vue": 1028,
    "web/src/components/admin/AdminOverviewTab.vue": 686,
    "web/src/components/chat/AssistantTurn.vue": 549,
    "web/src/components/digest/DigestView.vue": 1032,
    "web/src/stores/chat.ts": 773,
}

# 面向 Agent 的高频入口文档与技能体量预算（防补丁式膨胀，加新条款前先删旧或下沉为代码检查）
AGENT_CONTEXT_BUDGETS: dict[str, tuple[int, int]] = {
    "AGENTS.md": (15, 1200),
    "REVIEW.md": (36, 3000),
    "docs/PROJECT_STATUS.md": (45, 5500),
}
AGENT_SKILL_MD_BUDGET = (50, 4000)

# 架构分层依赖禁飞名单：(源码路径前缀, 禁止引入的模块前缀, 违规原因)
FORBIDDEN_IMPORTS: tuple[tuple[str, str, str], ...] = (
    ("src/trivae/data/", "trivae.interfaces", "数据层禁止反向依赖接口层"),
    ("src/trivae/data/", "trivae.query", "数据层禁止反向依赖查询编排层"),
    ("src/trivae/data/", "trivae.evaluation", "数据层禁止反向依赖评测层"),
    ("src/trivae/retrieval/", "trivae.interfaces", "检索层禁止反向依赖接口层"),
    ("src/trivae/query/", "trivae.interfaces", "查询层禁止反向依赖接口层"),
    ("src/trivae/query/", "trivae.evaluation", "查询层禁止反向依赖评测层"),
    ("src/trivae/capabilities/", "trivae.interfaces", "能力工具层禁止反向依赖接口层"),
)

# 存量明确允许的尽力而为静默异常数量棘轮（只许降不许涨；预热/可选缓存/可选控制事件记录，新增须架构评审）
SILENT_EXCEPT_LIMITS: dict[str, int] = {
    "src/trivae/bootstrap/application.py": 2,
    "src/trivae/capabilities/web_search.py": 1,
    "src/trivae/interfaces/onebot_cli.py": 1,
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


def _iter_web_files() -> list[Path]:
    if not WEB_SRC_ROOT.exists():
        return []
    return [
        path
        for path in sorted(WEB_SRC_ROOT.rglob("*"))
        if path.is_file() and path.suffix in WEB_EXTENSIONS
    ]


def _module_name_for_path(path: Path) -> str:
    rel = path.relative_to(REPO_ROOT / "src").with_suffix("")
    parts = list(rel.parts)
    if parts and parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


def _extract_imports(path: Path) -> list[tuple[int, str]]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    current_mod = _module_name_for_path(path)
    current_pkg = current_mod.rsplit(".", 1)[0] if "." in current_mod else ""
    if path.name == "__init__.py":
        current_pkg = current_mod

    imports: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imports.append((node.lineno, alias.name))
        elif isinstance(node, ast.ImportFrom):
            if node.level == 0:
                base = node.module or ""
            else:
                pkg_parts = current_pkg.split(".") if current_pkg else []
                trim = node.level - 1
                prefix_parts = pkg_parts[: len(pkg_parts) - trim] if trim <= len(pkg_parts) else []
                base = ".".join(prefix_parts + ([node.module] if node.module else []))
            if base:
                imports.append((node.lineno, base))
                for alias in node.names:
                    if alias.name != "*":
                        imports.append((node.lineno, f"{base}.{alias.name}"))
    return imports


def _is_broad_exception_type(exc_type: ast.expr | None) -> bool:
    if exc_type is None:
        return True
    if isinstance(exc_type, ast.Name):
        return exc_type.id in {"Exception", "BaseException"}
    if isinstance(exc_type, ast.Tuple):
        return any(_is_broad_exception_type(elt) for elt in exc_type.elts)
    return False


def _is_silent_broad_except(handler: ast.ExceptHandler) -> bool:
    if not _is_broad_exception_type(handler.type) or len(handler.body) != 1:
        return False
    stmt = handler.body[0]
    if isinstance(stmt, ast.Pass):
        return True
    return isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant) and stmt.value.value is Ellipsis


class RepoGuardrailsTests(unittest.TestCase):
    def test_production_modules_respect_line_limits(self) -> None:
        violations: list[str] = []
        graduated: list[str] = []
        existing_paths: set[str] = set()

        for path in list(sorted(SRC_ROOT.rglob("*.py"))) + _iter_web_files():
            rel = path.relative_to(REPO_ROOT).as_posix()
            existing_paths.add(rel)
            line_count = len(path.read_text(encoding="utf-8").splitlines())
            if rel in LEGACY_MODULE_LINE_LIMITS and line_count <= NEW_MODULE_LINE_LIMIT:
                graduated.append(f"{rel}: {line_count} <= {NEW_MODULE_LINE_LIMIT}")
            limit = LEGACY_MODULE_LINE_LIMITS.get(rel, NEW_MODULE_LINE_LIMIT)
            if line_count > limit:
                violations.append(
                    f"{rel}: {line_count} lines > limit {limit} "
                    "(请按垂直功能/职责拆模块，禁止拆成无内聚的 *_helpers 垃圾桶)"
                )

        stale_exemptions = sorted(set(LEGACY_MODULE_LINE_LIMITS) - existing_paths)
        self.assertEqual(stale_exemptions, [], f"Remove deleted files from LEGACY_MODULE_LINE_LIMITS: {stale_exemptions}")
        self.assertEqual(
            graduated,
            [],
            "Remove modules now within NEW_MODULE_LINE_LIMIT from LEGACY_MODULE_LINE_LIMITS:\n" + "\n".join(graduated),
        )
        self.assertEqual(violations, [], "Production module size guardrail failed:\n" + "\n".join(violations))

    def test_import_boundaries(self) -> None:
        violations: list[str] = []
        for path in sorted(SRC_ROOT.rglob("*.py")):
            rel = path.relative_to(REPO_ROOT).as_posix()
            applicable = [rule for rule in FORBIDDEN_IMPORTS if rel.startswith(rule[0])]
            if not applicable:
                continue
            reported: set[tuple[int, str]] = set()
            for lineno, imported in _extract_imports(path):
                for _, forbidden_prefix, reason in applicable:
                    if (lineno, forbidden_prefix) in reported:
                        continue
                    if imported == forbidden_prefix or imported.startswith(f"{forbidden_prefix}."):
                        reported.add((lineno, forbidden_prefix))
                        violations.append(f"{rel}:{lineno} forbidden import `{imported}` — {reason}")
        self.assertEqual(violations, [], "Architecture import boundary violated:\n" + "\n".join(violations))

    def test_no_silent_broad_excepts(self) -> None:
        violations: list[str] = []
        stale_allowlist: list[str] = []
        existing_paths: set[str] = set()
        for path in sorted(SRC_ROOT.rglob("*.py")):
            rel = path.relative_to(REPO_ROOT).as_posix()
            existing_paths.add(rel)
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=rel)
            hits = [
                node.lineno
                for node in ast.walk(tree)
                if isinstance(node, ast.ExceptHandler) and _is_silent_broad_except(node)
            ]
            allowed = SILENT_EXCEPT_LIMITS.get(rel, 0)
            if len(hits) > allowed:
                lines = ", ".join(str(lineno) for lineno in hits)
                violations.append(
                    f"{rel}: {len(hits)} silent broad excepts (lines {lines}) > limit {allowed}"
                )
            elif allowed > 0 and len(hits) < allowed:
                stale_allowlist.append(f"{rel}: actual {len(hits)} < limit {allowed}")

        stale_allowlist.extend(
            f"{rel}: deleted" for rel in sorted(set(SILENT_EXCEPT_LIMITS) - existing_paths)
        )
        self.assertEqual(
            stale_allowlist,
            [],
            "Tighten or remove obsolete entries in SILENT_EXCEPT_LIMITS:\n" + "\n".join(stale_allowlist),
        )
        self.assertEqual(violations, [], "Silent exception swallowing detected:\n" + "\n".join(violations))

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

    def test_agent_context_docs_stay_within_budget(self) -> None:
        violations: list[str] = []

        def check_doc(path: Path, max_lines: int, max_bytes: int) -> None:
            raw = path.read_bytes()
            lines = len(raw.decode("utf-8").splitlines())
            rel = path.relative_to(REPO_ROOT).as_posix()
            if lines > max_lines or len(raw) > max_bytes:
                violations.append(
                    f"{rel}: {lines} lines / {len(raw)} bytes > budget ({max_lines} lines / {max_bytes} bytes); "
                    "先合并删旧或把历史记录移入 DEVLOG，禁止补丁式膨胀"
                )

        for rel, (max_lines, max_bytes) in AGENT_CONTEXT_BUDGETS.items():
            check_doc(REPO_ROOT / rel, max_lines, max_bytes)
        skills_root = REPO_ROOT / ".agents" / "skills"
        if skills_root.exists():
            for skill_md in sorted(skills_root.rglob("SKILL.md")):
                check_doc(skill_md, *AGENT_SKILL_MD_BUDGET)

        self.assertEqual(violations, [], "Agent context budget exceeded:\n" + "\n".join(violations))


if __name__ == "__main__":
    unittest.main()
