# SPDX-FileCopyrightText: 2026 Brookhaven Science Associates, LLC.
# SPDX-License-Identifier: Apache-2.0

"""The ``mspack`` command line interface.

Parses options, resolves configuration and delegates to the phase / deploy
modules.  It carries no build logic itself.
"""

import os
import subprocess
import sys
from pathlib import Path

import click

from . import deploy, phases
from . import image as image_mod
from . import survey as survey_mod
from .config import BUNDLED_ROOT, Config
from .container import ContainerError, Engine
from .deploy.base import DeployRequest

CONTEXT_SETTINGS = dict(help_option_names=["-h", "--help"])


class App:
    """Shared state: resolved Config plus a ready Engine."""

    def __init__(self, root, conf, engine, dry_run, base_distro=None,
                 meta_dir=None):
        overrides = {}
        if base_distro:
            overrides["BASE_DISTRO"] = base_distro
        if meta_dir:
            overrides["META_DIR"] = meta_dir
        self.cfg = Config.load(root=Path(root) if root else None,
                               conf=Path(conf) if conf else None,
                               overrides=overrides or None)
        eng = engine or self.cfg.engine
        self.engine = Engine(engine=eng, dry_run=dry_run)


@click.group(context_settings=CONTEXT_SETTINGS)
@click.option("--root", type=click.Path(file_okay=False), default=None,
              help="Use this multispack root (dir with bin/ config/ containers/ "
                   "tests/) instead of the one shipped with mspack; also "
                   "$MULTISPACK_ROOT.")
@click.option("--conf", type=click.Path(dir_okay=False), default=None,
              help="Path to multispack.conf (default: the nearest one in the "
                   "current directory or its parents; with --root, "
                   "<root>/multispack.conf).")
@click.option("--engine", default=None,
              help="Container engine override (default: config ENGINE).")
@click.option("--base-distro", default=None,
              help="Base distro key from config/distros.yaml (sets the glibc "
                   "floor + builder); default: config BASE_DISTRO. See "
                   "`mspack survey table`.")
@click.option("--meta-dir", default=None, type=click.Path(file_okay=False),
              help="Directory for phase records/logs, mounted at "
                   "/multispack/meta (default: config META_DIR, else "
                   "./meta in the current directory).")
@click.option("--dry-run", is_flag=True,
              help="Print the container commands that would run; execute none.")
@click.pass_context
def cli(ctx, root, conf, engine, base_distro, meta_dir, dry_run):
    """mspack: build and deploy the multispack Strategy B Spack stack."""
    try:
        ctx.obj = App(root, conf, engine, dry_run, base_distro=base_distro,
                      meta_dir=meta_dir)
    except (OSError, ValueError) as err:
        _fail(str(err))


def _fail(msg: str):
    click.secho(f"mspack: {msg}", fg="red", err=True)
    sys.exit(1)


def _run(fn, *args, **kwargs):
    try:
        fn(*args, **kwargs)
    except (ContainerError, FileNotFoundError, FileExistsError, ValueError,
            OSError, RuntimeError) as err:
        _fail(str(err))


@cli.command()
@click.pass_context
def volumes(ctx):
    """Create the three podman volumes and seed their layout."""
    _run(phases.volumes, ctx.obj.cfg, ctx.obj.engine)


@cli.command()
@click.argument("names", nargs=-1)
@click.pass_context
def images(ctx, names):
    """Build container images (default: builder + all validators)."""
    _run(phases.images, ctx.obj.cfg, ctx.obj.engine, list(names) or None)


@cli.command()
@click.pass_context
def bootstrap(ctx):
    """Clone Spack into /cvmfs, install site config, bootstrap clingo."""
    _run(phases.bootstrap, ctx.obj.cfg, ctx.obj.engine)


@cli.command()
@click.argument("specs", nargs=-1)
@click.pass_context
def compiler(ctx, specs):
    """Build the self-hosted GCC_SPEC base + payload, plus any extra SPECS.

    Each extra SPEC (e.g. gcc@14) is built from the GCC_SPEC base; a spec older
    than the base is built best-effort with a warning.
    """
    _run(phases.compiler, ctx.obj.cfg, ctx.obj.engine, list(specs))


@cli.command("compiler-validate")
@click.argument("names", nargs=-1)
@click.pass_context
def compiler_validate(ctx, names):
    """Prove the shipped GCC_TARGET_SPEC runs (and builds) in validator images.

    NAMES default to VALIDATORS + DEVEL_VALIDATORS; /cvmfs is mounted read-only.
    """
    _run(phases.compiler_validate, ctx.obj.cfg, ctx.obj.engine,
         list(names) or None)


@cli.command()
@click.argument("spack_yaml", type=click.Path(dir_okay=False))
@click.option("-i", "--image", default=None,
              help="build image (default: MAKENV_IMAGE, i.e. builder).")
@click.option("-n", "--name", default=None,
              help="env name under /cvmfs/env (default: the yaml's parent dir).")
@click.option("-r", "--repos", "repos", multiple=True, metavar="[NAME=]DIR",
              help="local recipe-repo clone, mounted read-only at "
                   "$CVMFS_ROOT/repos/NAME (NAME defaults to DIR's basename). "
                   "Repeatable.  '=DIR' mounts DIR as $CVMFS_ROOT/repos itself "
                   "(legacy, alone only).")
@click.option("--managed/--directory", "managed", default=None,
              help="managed named env vs by-path directory env "
                   "(default: MAKENV_MANAGED).")
@click.option("--no-check", "nocheck", is_flag=True,
              help="skip the pre-install container capability gates.")
@click.pass_context
def makenv(ctx, spack_yaml, image, name, repos, managed, nocheck):
    """Concretize + install an arbitrary Spack env (SPACK_YAML) into the store."""
    _run(phases.makenv, ctx.obj.cfg, ctx.obj.engine, spack_yaml,
         image=image, name=name, repos=list(repos), managed=managed, nocheck=nocheck)


@cli.command("image")
@click.option("-e", "--env", "env", required=True,
              help="env name (a dir under $CVMFS_ROOT/env, or a managed env).")
@click.option("-b", "--base", default=None,
              help="runtime base: an mspack image name (e.g. alma9-devel) or a "
                   "full image ref (default: <BASE_DISTRO>-devel).")
@click.option("-t", "--tag", default=None,
              help="image tag (default: IMG_PREFIX/<env>:<YYYYMMDD>).")
@click.option("--closure", "scope", flag_value="closure", default=True,
              help="ship only the env's link/run closure (+ compilers) [default].")
@click.option("--all-store", "scope", flag_value="all",
              help="ship every installed spec in the store.")
@click.option("--compilers", type=click.Choice(["target", "all", "none"]),
              default="target", show_default=True,
              help="store compilers to ship: GCC_TARGET_SPEC, all, or none.")
@click.option("-r", "--repos", "repos", multiple=True, metavar="[NAME=]DIR",
              help="the same local recipe clones given to makenv --repos "
                   "(they ship in the image at $CVMFS_ROOT/repos/NAME).")
@click.option("--no-bootstrap", "bootstrap", is_flag=True, default=True,
              flag_value=False,
              help="do not bake clingo for the base's python (no concretizing).")
@click.option("--spack-deps/--no-spack-deps", default=True, show_default=True,
              help="add the OS tools Spack needs (git, python3, ...) to the base "
                   "as a small <base>-spack layer.")
@click.option("--workdir", default=None, type=click.Path(file_okay=False),
              help="scratch dir for the payload (needs ~payload size; default "
                   "$TMPDIR/mspack-image-<env>).")
@click.option("--keep", is_flag=True, help="keep the work dir (plan, payload).")
@click.option("--sif", "sif_out", default=None, type=click.Path(dir_okay=False),
              help="also convert the result to this Apptainer SIF.")
@click.pass_context
def image_cmd(ctx, env, base, tag, scope, compilers, repos, bootstrap,
              spack_deps, workdir, keep, sif_out):
    """Build a monolithic OCI runtime image of one built env (podman).

    Ships the env's install closure, Spack + read-only site config, the env dir
    (view, spack.yaml, spack.lock), its recipe repos and a clingo bootstrap, as
    one layer over a runtime base; excludes stage/caches/buildcache/tmp.
    """
    def _do():
        rec = image_mod.image(ctx.obj.cfg, ctx.obj.engine, env, base=base,
                              tag=tag, scope=scope, compilers=compilers,
                              repos=list(repos), bootstrap=bootstrap,
                              spack_deps=spack_deps, workdir=workdir, keep=keep)
        if sif_out:
            image_mod.sif(ctx.obj.cfg, ctx.obj.engine, rec["tag"], sif_out,
                          force=True)
    _run(_do)


@cli.command("sif")
@click.argument("image_ref")
@click.argument("out", required=False)
@click.option("-f", "--force", is_flag=True, help="overwrite OUT.")
@click.option("--workdir", default=None, type=click.Path(file_okay=False),
              help="scratch dir for the oci-archive (default $TMPDIR).")
@click.pass_context
def sif_cmd(ctx, image_ref, out, force, workdir):
    """Convert podman image IMAGE_REF to an Apptainer SIF OUT
    (default: <name>-<tag>.sif)."""
    _run(image_mod.sif, ctx.obj.cfg, ctx.obj.engine, image_ref, out,
         workdir=workdir, force=force)


@cli.command("export-conda")
@click.argument("dest", required=False)
@click.option("--env", "env", default=None,
              help="convert an env's roots+deps (default: everything installed).")
@click.option("--spec", "specs", multiple=True,
              help="convert these specs' closures (repeatable).")
@click.option("-j", "--jobs", type=int, default=0, show_default=True,
              help="spaxi conversion parallelism (0 = one per CPU).")
@click.option("-i", "--image", default=None,
              help="build image to run spaxi in (default: MAKENV_IMAGE).")
@click.option("-l", "--log-sink", default=None,
              help="forward spaxi --log-sink (stderr|stdout|container PATH).")
@click.option("-L", "--log-level", default=None,
              help="forward spaxi --log-level (debug|info|warning|error).")
@click.option("-z", "--compression-level", "zlevel", type=int, default=None,
              help="forward spaxi -z: zstd level 1-22 (spaxi default 19).")
@click.option("--from-image", "from_image", default=None, metavar="REF|SIF",
              help="convert the store baked into a runtime image (from `mspack "
                   "image`) instead of the build volumes: a podman image ref, or "
                   "an Apptainer .sif file.")
@click.option("--workdir", default=None, type=click.Path(file_okay=False),
              help="--from-image scratch dir (spack user cache, tmp, spaxi venv "
                   "+ python; kept for re-runs). Default "
                   "$TMPDIR/mspack-conda-<image>.")
@click.option("--with-compiler", is_flag=True,
              help="--from-image: also convert the image's shipped compiler "
                   "(gcc@15) and pin it in --meta; its bootstrap closure gets "
                   ">=version pins so it installs next to the stack.")
@click.option("--meta", "meta", default=None, metavar="NAME[=VERSION]",
              help="also build meta-package NAME pinning the env's roots (and "
                   "every --spec), carrying the env's activation (default "
                   "VERSION: today, YYYY.MM.DD).")
@click.pass_context
def export_conda(ctx, dest, env, specs, jobs, image, log_sink, log_level,
                 zlevel, from_image, workdir, with_compiler, meta):
    """Convert installed Spack packages into a conda channel DEST.

    DEST is a local directory (default: DEPLOY_DIR).  With --env, converts that
    env's packages and their runtime deps, plus any --spec; with only --spec,
    those specs' closures; with neither, everything installed.  The store is
    the build volumes, or with --from-image the one inside a runtime image.
    """
    cfg = ctx.obj.cfg
    dest = dest or cfg.get("DEPLOY_DIR")
    req = DeployRequest(dest=dest, env=env, specs=list(specs), options={
        "jobs": jobs, "image": image, "log_sink": log_sink,
        "log_level": log_level, "from_image": from_image,
        "workdir": workdir, "meta": meta, "zlevel": zlevel,
        "with_compiler": with_compiler})
    _run(deploy.get("conda")().run, cfg, ctx.obj.engine, req)


@cli.group(invoke_without_command=True)
@click.option("--json", "as_json", is_flag=True, help="emit JSON, not text.")
@click.pass_context
def survey(ctx, as_json):
    """Survey Linux distros: glibc/gcc coverage from config/distros.yaml.

    With no subcommand, prints the glibc-coverage report (which distro releases
    a stack built on each glibc floor can run on).
    """
    if ctx.invoked_subcommand is None:
        cfg = ctx.obj.cfg
        catalog = survey_mod.load_catalog(cfg.root, cfg.distros_yaml)
        click.echo(survey_mod.report(catalog, as_json=as_json))


@survey.command("table")
@click.option("--json", "as_json", is_flag=True, help="emit JSON, not text.")
@click.pass_context
def survey_table(ctx, as_json):
    """Print the raw distro catalog (glibc, default gcc, image, EOL, ...)."""
    cfg = ctx.obj.cfg
    catalog = survey_mod.load_catalog(cfg.root, cfg.distros_yaml)
    click.echo(survey_mod.table(catalog, as_json=as_json))


@survey.command("probe")
@click.argument("names", nargs=-1)
@click.option("-o", "--output", default=None, type=click.Path(dir_okay=False),
              help="write the refreshed catalog here (default: in place, or "
                   "./distros.yaml when reading the catalog shipped with mspack).")
@click.pass_context
def survey_probe(ctx, names, output):
    """Refresh glibc/gcc by pulling each distro image and reading it.

    NAMES limits the probe to those catalog keys (default: all).  If anything
    changed, writes the updated catalog, preserving its comments.  Set
    DISTROS_YAML (conf or environment) to use a catalog written elsewhere.
    """
    cfg = ctx.obj.cfg

    def _do():
        src = cfg.distros_yaml
        out = Path(output) if output else src
        if not output and src == survey_mod.catalog_path(BUNDLED_ROOT):
            out = Path.cwd() / "distros.yaml"
            if out.exists():
                raise FileExistsError(
                    f"survey probe: {out} exists; set DISTROS_YAML to it to "
                    f"refresh it in place, or give --output")
        results = survey_mod.probe(cfg.root, ctx.obj.engine, list(names) or None,
                                   path=src, out=out)
        for r in results:
            click.echo(f"  {r['key']:<12} {r.get('status', '')}")
        if out != src and out.is_file():
            click.echo(f"wrote {out}; set DISTROS_YAML={out} to use it")
    _run(_do)


@cli.command("config")
@click.argument("key", required=False)
@click.pass_context
def config_cmd(ctx, key):
    """Show resolved configuration (all values, or one KEY)."""
    cfg = ctx.obj.cfg
    if key:
        click.echo(cfg.get(key))
        return
    click.echo(f"# root: {cfg.root}")
    click.echo(f"# conf: {cfg.conf or '(none)'}")
    for k in sorted(cfg.values):
        click.echo(f"{k}={cfg.values[k]}")


@cli.command("legacy", add_help_option=False, context_settings=dict(
    ignore_unknown_options=True, allow_interspersed_args=False))
@click.argument("args", nargs=-1, type=click.UNPROCESSED)
@click.pass_context
def legacy(ctx, args):
    """Run multispack.sh, for the commands mspack has not ported.

    These include cache-export, cache-client, conda-export to a remote host,
    the ROOT pipeline (concretize, stack, ..., validate), viewgroups, sbom,
    report, status, shell and runenv.  The script gets mspack's resolved
    configuration.  `mspack legacy help` lists every command.
    """
    cfg = ctx.obj.cfg
    argv = ["bash", str(cfg.root / "multispack.sh"), *args]
    if ctx.obj.engine.dry_run:
        click.echo("[dry-run] " + " ".join(argv), err=True)
        return
    env = dict(os.environ)
    env.update(cfg.values)
    env["ENGINE"] = ctx.obj.engine.engine
    # The script lets its conf override the environment; ours is already merged.
    env["MULTISPACK_CONF"] = os.devnull
    env["MULTISPACK_TOP"] = str(cfg.state_dir)
    sys.exit(subprocess.run(argv, env=env).returncode)


def main():
    cli(prog_name="mspack")


if __name__ == "__main__":
    main()
