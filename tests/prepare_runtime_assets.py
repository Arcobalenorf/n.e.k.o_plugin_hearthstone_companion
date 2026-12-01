"""Build the pinned official chat frontend and prepare its runtime identity contract.

This prepares reproducible input metadata, never a real-host chain evidence record.
All build/export intermediates belong to a new --work-dir; source stays untouched.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import tarfile
import tempfile
from pathlib import Path, PurePosixPath
from typing import Any

import neko_answer_isolated_matrix as matrix
from owned_process import communicate_with_tree_cleanup, process_group_options, spawn_owned_process
from release_evidence import EXPECTED_NEKO_REVISION

_BUILD_NODE_MAJOR = 24


def _export_frontend(source_root: Path, destination_root: Path, revision: str) -> None:
    """Add only frontend files from the same immutable git revision."""
    with tempfile.NamedTemporaryFile(dir=destination_root.parent, suffix=".tar", delete=False) as temporary:
        archive_path = Path(temporary.name)
    try:
        subprocess.run(
            ["git", "-C", str(source_root), "archive", "--format=tar",
             f"--output={archive_path}", revision, matrix._CHAT_ASSET_SOURCE_PATH],
            check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=120,
        )
        with tarfile.open(archive_path, mode="r:") as archive:
            prefix = PurePosixPath(matrix._CHAT_ASSET_SOURCE_PATH)
            for member in archive:
                relative = PurePosixPath(member.name)
                if relative.is_absolute() or ".." in relative.parts:
                    raise ValueError("frontend_source_export_invalid")
                if relative in prefix.parents and member.isdir():
                    continue
                if relative != prefix and prefix not in relative.parents:
                    raise ValueError("frontend_source_export_invalid")
                target = destination_root.joinpath(*relative.parts)
                if member.isdir():
                    target.mkdir(parents=True, exist_ok=True)
                elif member.isfile():
                    source = archive.extractfile(member)
                    if source is None:
                        raise ValueError("frontend_source_export_invalid")
                    target.parent.mkdir(parents=True, exist_ok=True)
                    with source, target.open("wb") as output:
                        shutil.copyfileobj(source, output)
                else:
                    raise ValueError("frontend_source_export_invalid")
    finally:
        archive_path.unlink(missing_ok=True)


def _manifest_for_assets(
    source_root: Path, runtime_root: Path, revision: str, assets: Path, *, node_major: int,
) -> dict[str, Any]:
    source_export = matrix._export_tracked_runtime(source_root, runtime_root, revision)
    destination = runtime_root / "static/react/neko-chat"
    destination.mkdir(parents=True, exist_ok=True)
    files: dict[str, dict[str, Any]] = {}
    for name in matrix._CHAT_ASSET_NAMES:
        asset = assets / name
        if asset.is_symlink() or not asset.is_file() or asset.stat().st_size <= 0:
            raise ValueError("built_chat_assets_invalid")
        files[name] = {"bytes": asset.stat().st_size, "sha256": matrix._sha256(asset)}
        shutil.copyfile(asset, destination / name)
    fingerprint = matrix._runtime_tree_fingerprint(runtime_root)
    return {
        "schema": matrix._CHAT_ASSET_MANIFEST_SCHEMA,
        "neko_revision": revision,
        "runtime": {
            "export_method": source_export["method"],
            "root_git_tree": source_export["root_tree"],
            "source_file_count": source_export["file_count"],
            "final_file_count": fingerprint["file_count"],
            "final_sha256": fingerprint["sha256"],
        },
        "source": {
            "path": matrix._CHAT_ASSET_SOURCE_PATH,
            "git_tree": matrix._git_object_id(source_root, f"{revision}:{matrix._CHAT_ASSET_SOURCE_PATH}"),
            "node_major": node_major,
            "install_command": "npm ci",
            "build_command": "npm run build",
        },
        "assets": files,
    }


def _build_step(command: list[str], *, cwd: Path, log_file: Path, timeout: float) -> None:
    with log_file.open("wb") as output:
        process = spawn_owned_process(
            command, cwd=cwd, stdout=output, stderr=subprocess.STDOUT, **process_group_options(),
        )
        communicate_with_tree_cleanup(process, timeout=timeout)
        if process.returncode:
            raise ValueError("chat_frontend_build_failed")


def prepare(source_root: Path, work_dir: Path, manifest_path: Path, *, revision: str) -> dict[str, Any]:
    source_root = source_root.resolve(strict=True)
    manifest_path = manifest_path.resolve(strict=False)
    if source_root == manifest_path or source_root in manifest_path.parents:
        raise ValueError("manifest_must_be_outside_official_source")
    identity = matrix._neko_source_identity(source_root)
    if identity != {"revision": revision, "clean": True}:
        raise ValueError("clean_pinned_neko_source_required")
    node = shutil.which("node")
    npm = shutil.which("npm.cmd" if os.name == "nt" else "npm")
    if not node or not npm:
        raise ValueError("node_and_npm_required")
    version = subprocess.run([node, "--version"], check=True, capture_output=True, text=True, timeout=10).stdout.strip()
    match = re.fullmatch(r"v(\d+)\.(\d+)\.(\d+)", version)
    if match is None:
        raise ValueError("node_version_unavailable")
    node_major = int(match[1])
    if node_major != _BUILD_NODE_MAJOR:
        raise ValueError("runtime_asset_preparation_requires_node_24")
    # Never export/build into the official checkout, even if the caller misconfigures paths.
    work_dir = work_dir.resolve(strict=False)
    if work_dir == source_root or source_root in work_dir.parents or work_dir in source_root.parents:
        raise ValueError("build_workspace_must_be_separate")
    work_dir.parent.mkdir(parents=True, exist_ok=True)
    work_dir.mkdir(exist_ok=False)
    build_root = work_dir / "build-source"
    matrix._export_tracked_runtime(source_root, build_root, revision)
    _export_frontend(source_root, build_root, revision)
    frontend = build_root / matrix._CHAT_ASSET_SOURCE_PATH
    _build_step([npm, "ci"], cwd=frontend, log_file=work_dir / "npm-ci.log", timeout=900)
    _build_step([npm, "run", "build"], cwd=frontend, log_file=work_dir / "npm-build.log", timeout=600)
    assets = work_dir / "assets"
    assets.mkdir()
    for name in matrix._CHAT_ASSET_NAMES:
        candidate = build_root / "static/react/neko-chat" / name
        if candidate.is_symlink() or not candidate.is_file():
            raise ValueError("built_chat_assets_invalid")
        shutil.copyfile(candidate, assets / name)
    with tempfile.TemporaryDirectory(prefix="runtime-identity-", dir=work_dir) as temporary:
        temporary_root = Path(temporary)
        manifest = _manifest_for_assets(
            source_root, temporary_root / "runtime", revision, assets, node_major=node_major,
        )
        staged = temporary_root / "manifest.json"
        staged.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        previous = matrix._RUNTIME_ASSET_MANIFEST_PATH
        try:
            matrix._RUNTIME_ASSET_MANIFEST_PATH = staged
            matrix._prepare_runtime(source_root, temporary_root / "roundtrip", assets, revision=revision)
        finally:
            matrix._RUNTIME_ASSET_MANIFEST_PATH = previous
        if matrix._neko_source_identity(source_root) != identity:
            raise ValueError("neko_source_changed_during_preparation")
        manifest_path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=manifest_path.parent, prefix=".runtime-manifest-", delete=False) as output:
            atomic_path = Path(output.name)
            output.write(staged.read_bytes())
        try:
            atomic_path.replace(manifest_path)
        finally:
            atomic_path.unlink(missing_ok=True)
    return {
        "status": "runtime_inputs_prepared",
        "neko_revision": revision,
        "node_version": version,
        "assets": str(assets),
        "manifest": str(manifest_path),
        "real_host_chain_evidence_generated": False,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--neko-root", type=Path, required=True)
    parser.add_argument("--work-dir", type=Path, required=True)
    parser.add_argument("--manifest", type=Path, default=Path(__file__).with_name("neko_runtime_assets.json"))
    parser.add_argument("--revision", default=EXPECTED_NEKO_REVISION)
    args = parser.parse_args()
    if args.revision != EXPECTED_NEKO_REVISION:
        parser.error("revision must match the current release evidence contract")
    result = prepare(args.neko_root, args.work_dir, args.manifest, revision=args.revision)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
