# Composing repositories (0.9)

Every project owns its configuration and `modules/<module>/Snakefile` files.
A root imports modules through one assembly:

```python
from pathlib import Path
from snakemake_contracts import WorkflowAssembly

configfile: "config.yaml"
assembly = WorkflowAssembly(workflow, Path(workflow.snakefile).parent, config)
assembly.include("consumer")

rule all:
    default_target: True
    input: assembly.require("consumer", "result")
```

Module Snakefiles use `ctx = module_context(workflow, config)`. `ctx.out`,
`ctx.require`, `ctx.python`, `ctx.producer_out_dir` and `ctx.catalog` share the
resolved owner. The small `WorkflowLike` interface (Snakefile path and config
loader) is sufficient: plain configuration data transports dependency requests.

In the root's `config.yaml`:

```yaml
repository:
  id: analysis
  shared: [regions]
  connections:
    source:
      path: ../source-project
      configfile: config.yaml
  bindings:
    observations: source::observations
consumer:
  out: build/consumer
regions:
  nation_label: France
```

An unqualified `ctx.require("observations", "table")` uses the explicit binding
above. Without that binding it stays in the module's own project. Direct
`ctx.require("source::observations", "table")` is equivalent. The connection
alias belongs to the declaring project. The source project can declare its own
connections, and its producers receive its configuration, shared values and
bindings. No sibling scanning or importing foreign root Snakefiles takes place.

Connection paths are relative to the declaring checkout. For a nested checkout,
change `../source-project` to `vendor/source-project`; all other code is identical.
Submodules and separate checkouts work alike. Unused connections are neither
opened nor validated. Project ids must identify unique checkouts in one assembly.
Repeated paths to the same canonical checkout reuse its modules; conflicting
config filenames or duplicate ids at different checkouts are errors.

The module config comes from the owning project's module block plus the shared
keys (by default `regions`). Optional `module_defaults` selections read only the
listed `file`/`fields` from that module, with explicit project values taking
precedence. Assembly metadata lives under reserved `__contracts__`, separately
from `ctx.config`. It identifies the owner and module and references the owner's
effective config and an assembly-scoped request queue; it contains only
serializable data. Project configs are referenced, never recursively copied
through connections.
References to already active projects retain their effective root settings,
including invocation overrides, when a transitive connection points back to them.
Snakemake reconstructs jobs by reexecuting the root, recreating the workflow's
resolver and import closure. This is exercised by real Python `run:` jobs under
Snakemake 9.27.0, including a second up-to-date run.

`out`, `data` and `cache` default to the owner's module-local directories.
Configured relative directories are relative to that checkout. Lexical paths
are retained in both inputs and rule outputs, including symlinked build paths.
The resolver checks physical paths for overlapping active output directories:
distinct project/module instances cannot write the same tree. Existing shared
build symlinks may therefore need separate output destinations before connecting
two projects. Separate Snakemake processes still need separate writable builds
or one execution owner.

An owning project can provide a composition-only overlay by reference:

```yaml
# config.composed.yaml in the producer checkout
repository:
  extends: config.yaml
  build_root: .composition-build
```

Select it with the connection's `configfile`. `build_root` explicitly places
each module's `out`, `data` and `.cache` under `<build_root>/<module>/`, overriding
its directory settings while retaining the owner's scientific configuration.
Existing artifacts can be copied into that separate build as a deliberate
optimization; sharing writable symlinks between active instances is rejected.

Local namespaces use `<mangled-module>_*`; foreign namespaces use
`<mangled-project>__<mangled-module>_*`. Collisions after mangling are errors.
An owning project can select a subset of a module's rules explicitly:

```yaml
repository:
  id: source
  rules:
    acquisition: [all, remote_prepare]
```

`ctx.python("source::observations", "lookups")` locates a Python export without
importing its data workflow. `ctx.catalog("source::observations")` locates its
`publication_metrics.json`; a different module-local filename can be supplied.
Root callers use `assembly.resolver.source(producer, name, kind="python")` and
`assembly.catalog(producer, filename)`. These requests use the same owner and
bindings as data contracts.

## Construction and laziness

Data requests made during a module import enqueue producers. The assembly
imports each queued module once, after the previous import returns and before
DAG planning. It uses Snakemake's module/use-rule implementation, without
rewriting source files, speculative parsing, or importing consumer deployment
hooks. Default targets and deployment remain the root's responsibility.

The guarantee is at the module/import boundary. All top-level Python in an
imported Snakefile executes. An eager `require` in an unused rule still activates
that producer and can fail if its checkout is absent. Resolve dependencies at
parse time; a first request deferred until an input function executes during DAG
planning cannot register new producer rules. Import that producer explicitly
with `assembly.include(...)` before planning. A first late request for an
unregistered producer fails with that instruction. Only the selected target's jobs run.
Repository declaration cycles and reciprocal module requests are allowed.
Static cycles between registered rule outputs and inputs report the rule/path
chain. Snakemake diagnoses wildcard and dynamic cycles during DAG construction.
Source-only Python/catalog references create no data edge.

## Inspection and validation

```sh
snakemake-contracts --repo-root . resolve consumer result
snakemake-contracts --repo-root . inspect consumer source::observations
snakemake -n --verbose
snakemake --dag
```

CLI resolution uses the same module-location model as assembly. `inspect`
reports selected project, module, checkout, output destination and namespace,
without printing configuration values or importing Snakefiles. Use the actual
workflow dry run/graph to inspect the transitive import closure.

The executable integration fixture creates sibling A/B/C checkouts with
same-named modules, distinct settings, a configured symlinked output tree and
an absent unused connection:

```sh
PYTHONPATH=src python -m unittest discover -s tests -p test_composition.py -v
```

It checks graph/dry-run construction without jobs, subprocess reconstruction,
the owner-specific values `abc`/`bc`/`c`, and an up-to-date second build. Resolver
tests cover cycles, collisions, request chains and source-only requests.
