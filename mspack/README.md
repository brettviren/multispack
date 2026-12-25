# mspack

Structured Python orchestration for the multispack Strategy B Spack stack: build
with Spack in podman containers against a chosen "floor" glibc, so the binaries run
on that and every newer glibc-based distribution.

`mspack` began inside the [multispack](https://github.com/brettviren/multispack)
repository as the companion to its `multispack.sh`.  It is now self-contained: the
scripts, Containerfiles and configuration it needs ship as package data.

`mspack` owns configuration, a single container-engine seam, and the CLI. For the
build phases it follows a **strangler-fig** strategy: `volumes` and `images` are
implemented natively; `bootstrap` and `compiler` **delegate** to the existing,
validated `bin/phase-*.sh` (run in the builder image with exactly the mounts and
environment `multispack.sh` uses), so there is one source of build truth during
the transition. The new domain — config evolution, environment merging, Fermilab
ingest, deployment plugins — grows here in Python.  Commands not yet ported are
reached with `mspack legacy`, which runs the shipped `multispack.sh`.

## Layout

```
src/mspack/
  config.py     # defaults mirroring multispack.sh; reads multispack.conf + env
  container.py  # the one podman seam (argv construction + tee'd exec)
  meta.py       # phase records, stage_run-compatible (bin/report.py reads them)
  phases.py     # volumes, images, compiler-validate (native); bootstrap,
                #   compiler, makenv (delegate)
  image.py      # image (monolithic OCI runtime image of an env), sif (Apptainer)
  cli.py        # Click CLI: mspack <phase> / mspack makenv / mspack config
  deploy/       # deployment methods behind a plugin registry (entry points)
  data/         # the default multispack root, installed with the package:
    bin/        #   in-container phase scripts and tools
    config/     #   Spack site-config templates, distros.yaml catalog
    containers/ #   Containerfile.* for the builder, validators, runtime base
    tests/      #   in-container validation payload (not mspack's unit tests)
    multispack.sh, multispack.conf.example
```

`mspack config` prints the root in use.  `--root DIR` or `$MULTISPACK_ROOT` selects
another one with the same layout, such as a multispack checkout.

## Use

```sh
uv sync --extra dev
uv run mspack config                                 # show resolved config
uv run mspack --dry-run bootstrap                    # print the podman command
uv run mspack volumes                                # create + seed volumes
uv run mspack images builder                         # build the builder image
uv run mspack bootstrap                              # clone Spack, site config
uv run mspack compiler                               # build the GCC ladder
uv run mspack compiler-validate                      # shipped gcc in validators
uv run mspack makenv path/to/myenv/spack.yaml        # build an arbitrary env
uv run mspack image --env myenv --sif myenv.sif      # runtime image + SIF
uv run mspack legacy help                            # the not-yet-ported commands
uv run --extra dev pytest -q                         # unit tests
```

Configuration precedence (lowest to highest): built-in defaults → `multispack.conf`
→ process environment → global CLI options. `mspack` and the shell therefore agree
on every value.

### Per-project configuration

`mspack` reads the nearest `multispack.conf` in the current directory or its parents
(with `--root`, the one in that root); `--conf FILE` names one explicitly.  Start from
the `multispack.conf.example` in the root that `mspack config` prints.  It gives a
project its own volumes (`VOL_*`), images (`IMG_PREFIX`) and install root
(`CVMFS_HOST`).

Nothing is written to the installed package.  Phase records and logs go to `META_DIR`
(conf, env or `--meta-dir`; default `./meta`).  `DEPLOY_DIR` defaults to `./deploy`
and `SPAXI_SRC`, the [spaxi](https://github.com/brettviren/spaxi) checkout needed by
`export-conda`, to `./python/spaxi`; with `--root` those two are relative to that root.

`mspack survey probe` writes its refreshed distro catalog to `./distros.yaml` unless
given `--output`.  Set `DISTROS_YAML` to that file to use it.

### Local recipe repos: `makenv --repos`

`--repos` is repeatable.  `--repos DIR` mounts DIR read-only at
`$CVMFS_ROOT/repos/<basename DIR>`; `--repos NAME=DIR` at `$CVMFS_ROOT/repos/NAME`.
A `spack.yaml` refers to such a clone by path, e.g.
`$spack/../repos/NAME/spack_repo/<namespace>`.  Prefer git remotes in `repos:` for
reproducibility and use `--repos` as a development override.  The old single-dir
behaviour (DIR mounted *as* `$CVMFS_ROOT/repos`) is `--repos =DIR`, and it cannot be
combined with others.  `mspack image --repos` takes the same values so the clones
ship in the image.

### Runtime images: `mspack image`, `mspack sif`

`mspack image --env NAME [--base alma9-devel] [--tag T] [--closure|--all-store]
[--compilers target|all|none] [--sif OUT]` bakes one built env into a monolithic
OCI image in which Spack still works read-only; `mspack sif IMAGE [OUT]` converts
any podman image to an Apptainer SIF.  See `docs/deploy.md` (scheme 3).

## Testing

Unit tests here cover config layering, the engine argv, the phase wiring (via a
`dry_run` engine that records commands), the metadata records, and the deploy
registry, plus a wheel build that checks the shipped data. The container
**acceptance** scripts in `src/mspack/data/tests/` (which validate the built `/cvmfs`
artifact, see `mspack compiler-validate` and `mspack legacy validate`) remain the top
of the pyramid.
