# SPDX-FileCopyrightText: 2026 Brookhaven Science Associates, LLC.
# SPDX-License-Identifier: Apache-2.0
"""The multispack root shipped inside the package, and running from it."""

import os
import shutil
import subprocess
import zipfile
from pathlib import Path

import pytest
from click.testing import CliRunner

from mspack import image as image_mod
from mspack import phases, survey
from mspack.cli import cli
from mspack.config import BUNDLED_ROOT, DEFAULTS, Config
from mspack.container import Engine, RunResult

_PROJECT = Path(__file__).resolve().parent.parent


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for k in ("MULTISPACK_ROOT", *DEFAULTS):
        monkeypatch.delenv(k, raising=False)


def test_default_root_writes_only_to_cwd(tmp_path):
    cfg = Config.load()
    assert cfg.root == BUNDLED_ROOT and cfg.is_bundled
    assert cfg["DEPLOY_DIR"] == str(tmp_path / "deploy")
    assert cfg["SPAXI_SRC"] == str(tmp_path / "python" / "spaxi")
    assert cfg.meta_dir == tmp_path / "meta"
    # The shipped catalog resolves the base (not the no-catalog fallback).
    assert cfg.distro["glibc"] == "2.28"


def test_root_overrides(tmp_path, monkeypatch):
    monkeypatch.setenv("MULTISPACK_ROOT", str(tmp_path / "other"))
    assert Config.load().root == tmp_path / "other"


def test_conf_found_in_parent(tmp_path, monkeypatch):
    (tmp_path / "multispack.conf").write_text("BUILD_JOBS=3\n")
    sub = tmp_path / "a" / "b"
    sub.mkdir(parents=True)
    monkeypatch.chdir(sub)
    cfg = Config.load()
    assert cfg.jobs == 3 and cfg.conf == tmp_path / "multispack.conf"


def test_every_default_image_has_a_containerfile():
    cfg = Config.load()
    eng = Engine(dry_run=True)
    phases.images(cfg, eng)
    phases.images(cfg, eng, ["builder-cuda", "spack-runtime"])
    builds = [c for c in eng.calls if c[1] == "build"]
    assert {c[-1] for c in builds} == {str(BUNDLED_ROOT)}
    for key in ("debian12", "alma9"):
        c = Config.load(overrides={"BASE_DISTRO": key})
        assert c.builder_containerfile().is_file()


def test_container_scripts_used_by_mspack_exist(tmp_path):
    """Every /opt/multispack path a phase runs is in the mounted trees."""
    cfg = Config.load()
    eng = Engine(dry_run=True)
    (tmp_path / "e").mkdir()
    (tmp_path / "e" / "spack.yaml").write_text("spack: {}\n")
    phases.bootstrap(cfg, eng)
    phases.compiler(cfg, eng)
    phases.compiler_validate(cfg, eng, ["alma8"])
    phases.makenv(cfg, eng, tmp_path / "e" / "spack.yaml")
    scripts = {a for c in eng.calls for a in c
               if a.startswith("/opt/multispack/") and ":" not in a}
    scripts |= {w for w in image_mod._PLAN_SCRIPT.split()
                if w.startswith("/opt/multispack/")}
    assert len(scripts) == 7
    for s in scripts:
        f = BUNDLED_ROOT / Path(s).relative_to("/opt/multispack")
        assert f.is_file() and os.access(f, os.X_OK), f
    assert f"{BUNDLED_ROOT}/bin:/opt/multispack/bin:ro" in eng.calls[0]


class _ProbeEngine:
    engine, dry_run = "podman", False

    def run(self, image, argv, **kw):
        return RunResult(["run"], 0, "glibc=2.99\n")


def test_probe_never_writes_the_bundled_catalog(tmp_path, monkeypatch):
    monkeypatch.setattr("mspack.cli.Engine", lambda **kw: _ProbeEngine())
    src = survey.catalog_path(BUNDLED_ROOT)
    before = src.read_text()
    out = tmp_path / "distros.yaml"
    args = ["survey", "probe", "alma8"]
    res = CliRunner().invoke(cli, args)
    assert res.exit_code == 0, res.output
    assert src.read_text() == before and "2.99" in out.read_text()
    # A second run must not silently discard the first one's results...
    assert CliRunner().invoke(cli, args).exit_code != 0
    # ...but DISTROS_YAML selects that file for reading and refreshing.
    monkeypatch.setenv("DISTROS_YAML", "distros.yaml")
    assert Config.load().distro["glibc"] == "2.99"
    assert CliRunner().invoke(cli, args).exit_code == 0


def test_missing_distros_yaml_is_an_error(monkeypatch):
    monkeypatch.setenv("DISTROS_YAML", "nope.yaml")
    res = CliRunner().invoke(cli, ["config"])
    assert res.exit_code == 1 and "nope.yaml" in res.output


def test_git_commit_ignores_unrelated_repo(tmp_path):
    """A venv inside someone's repo must not lend its commit to our images."""
    git = ["git", "-C", str(tmp_path), "-c", "user.name=t", "-c", "user.email=t@t"]
    subprocess.run([*git, "init", "-q"], check=True)
    subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", "x"], check=True)
    root = tmp_path / "data"
    root.mkdir()
    (root / "multispack.sh").write_text("")
    assert image_mod._git_commit(root).startswith("mspack-")
    subprocess.run([*git, "add", "."], check=True)
    subprocess.run([*git, "commit", "-q", "-m", "y"], check=True)
    assert len(image_mod._git_commit(root)) == 40


def _legacy(*args):
    """Run for real: the script's output bypasses click's test runner."""
    import sys
    return subprocess.run([sys.executable, "-m", "mspack.cli", *args],
                          capture_output=True, text=True)


def test_legacy_runs_script_with_resolved_config(tmp_path):
    fake = tmp_path / "podman"
    fake.write_text('#!/bin/sh\nprintf "%s\\n" "$@"\n')
    fake.chmod(0o755)
    (tmp_path / "multispack.conf").write_text("IMG_PREFIX=localhost/proj\n")
    env = tmp_path / "env"
    env.mkdir()
    (env / "spack.yaml").write_text("spack: {}\n")

    res = _legacy("--engine", str(fake), "legacy", "report")
    assert res.returncode == 0, res.stderr
    assert "localhost/proj/builder:1" in res.stdout
    assert f"{tmp_path}/meta:/multispack/meta" in res.stdout
    assert f"{BUNDLED_ROOT}/bin:/opt/multispack/bin:ro" in res.stdout

    # viewgroups mounts the user's tree, not the package's.
    res = _legacy("--engine", str(fake), "legacy", "viewgroups", "--report", "env")
    assert res.returncode == 0, res.stderr
    assert f"{tmp_path}:/ms-repo" in res.stdout
    assert "/ms-repo/env" in res.stdout


def test_legacy_help_dry_run_and_exit_code(tmp_path):
    assert "cache-export" in _legacy("legacy", "--help").stdout
    assert _legacy("legacy", "no-such-command").returncode != 0
    res = _legacy("--dry-run", "legacy", "nuke")
    assert res.returncode == 0 and "[dry-run]" in res.stderr


@pytest.mark.skipif(not shutil.which("uv"), reason="needs uv to build")
def test_wheel_ships_the_whole_root(tmp_path):
    src = tmp_path / "src"
    shutil.copytree(_PROJECT, src, ignore=shutil.ignore_patterns(
        ".venv", ".git", "__pycache__", "*.egg-info", "build", "dist"))
    res = subprocess.run(["uv", "build", "-q", "-o", str(tmp_path / "dist"),
                          str(src)], capture_output=True, text=True)
    assert res.returncode == 0, res.stderr
    (whl,) = (tmp_path / "dist").glob("*.whl")     # built via the sdist
    root = src / "src" / "mspack" / "data"
    want = {str(p.relative_to(root)): bool(p.stat().st_mode & 0o100)
            for p in root.rglob("*") if p.is_file()}
    pre = "mspack/data/"
    with zipfile.ZipFile(whl) as z:
        got = {i.filename[len(pre):]: bool((i.external_attr >> 16) & 0o100)
               for i in z.infolist() if i.filename.startswith(pre)}
    assert got == want                             # same files, same exec bits
