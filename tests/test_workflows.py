from __future__ import annotations

import ast
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"
COMPILE_EXCLUDE = "-x '[/\\\\](.git|.venv|.pytest_cache|.ruff_cache|build|dist)[/\\\\]'"


@pytest.mark.parametrize("workflow_name", ["quality.yml", "release-quality.yml"])
def test_compileall_exclude_regex_is_single_quoted_for_bash(workflow_name: str) -> None:
    workflow = (WORKFLOWS / workflow_name).read_text(encoding="utf-8")
    assert COMPILE_EXCLUDE in workflow
    assert '-x "[/\\\\]' not in workflow


def test_release_quality_preserves_deterministic_evidence_and_version_checks() -> None:
    workflow = (WORKFLOWS / "release-quality.yml").read_text(encoding="utf-8")
    assert "Require deterministic real N.E.K.O chain evidence" in workflow
    assert "python tests/release_evidence.py" in workflow
    assert '.github/e2e-evidence/${RELEASE_TAG}.json' in workflow
    assert "plugin.toml and pyproject.toml versions differ" in workflow
    assert "release notes missing" in workflow
    assert "answer evidence" not in workflow
    assert "Run full Python test suite" in workflow
    assert "uses: ./.github/workflows/quality.yml" in workflow
    assert "uses: ./.github/workflows/stable-sdk.yml" in workflow


def test_release_grants_permissions_needed_by_official_attestation_job() -> None:
    workflow = (WORKFLOWS / "release.yml").read_text(encoding="utf-8")
    assert "  contents: write\n  id-token: write\n  attestations: write\n" in workflow
    assert "plugin-market-release.yml@main" in workflow
    assert "      neko-ref: main" in workflow
    assert "release-notes:" not in workflow


def test_sdk_check_uses_current_source_and_explicit_main_sdk_contract() -> None:
    workflow = (WORKFLOWS / "stable-sdk.yml").read_text(encoding="utf-8")
    assert "--allow-main-sdk" in workflow
    assert "sparse-checkout:" not in workflow
    assert "v0.8.3" not in workflow
    assert "63ffafd5d78a4bfa12aa6c635bebe97607341c80" in workflow


@pytest.mark.parametrize("kind", ["verify", "release"])
def test_managed_callers_match_current_official_cli_templates(kind: str) -> None:
    # The production CLI compares the entire release file, including whitespace.
    # Opt in with the checked-out source used by SDK smoke; no network in tests.
    source_root = os.environ.get("NEKO_SOURCE_ROOT")
    if not source_root:
        pytest.skip("set NEKO_SOURCE_ROOT to validate against official CLI templates")
    generator = Path(source_root) / "plugin/neko_plugin_cli/templates/generator.py"
    tree = ast.parse(generator.read_text(encoding="utf-8"))
    selected: list[ast.stmt] = []
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(
            isinstance(target, ast.Name) and target.id.startswith("MARKET_ACTIONS_")
            for target in node.targets
        ):
            selected.append(node)
        if isinstance(node, ast.FunctionDef) and node.name == f"render_{kind}_workflow":
            selected.append(node)
    namespace: dict = {"PluginSpec": object}
    exec(compile(ast.Module(body=selected, type_ignores=[]), str(generator), "exec"), namespace)
    expected = namespace[f"render_{kind}_workflow"](
        SimpleNamespace(plugin_id="hearthstone_companion")
    )
    assert (WORKFLOWS / f"{kind}.yml").read_text(encoding="utf-8") == expected
