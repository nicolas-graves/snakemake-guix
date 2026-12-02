"""Profile WorkflowAssembly parse time on a generated repository.

Not part of the test suite (outside ``testpaths``). Run it where ``snakemake`` and
``snakemake_contracts`` are importable, e.g. from ``contracts/``::

    PYTHONPATH=src python benchmarks/bench_assembly.py --modules 40
    PYTHONPATH=src python benchmarks/bench_assembly.py --modules 80

It generates ``--modules`` modules of ``--rules`` chained rules each (every module
requires the previous one through ``ctx.require``), a root Snakefile with one
``assembly.include()`` call per module, then runs ``python -m cProfile -m snakemake -n``
and prints the cumulative time of the composition hotspots. After the incremental
checks, ``_check_rule_outputs`` grows about linearly with ``--modules`` and the
YAML loader runs once per file.
"""
from __future__ import annotations

import argparse
import os
import pstats
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT_SNAKEFILE = """\
from pathlib import Path
from snakemake_contracts import WorkflowAssembly

configfile: 'config.yaml'
assembly = WorkflowAssembly(workflow, Path(workflow.snakefile).parent, config)
for index in range({modules}):
    assembly.include(f'm{{index}}')

rule all:
    default_target: True
    input: assembly.require('m{last}', 'value')
"""

MODULE_SNAKEFILE = """\
from pathlib import Path
from snakemake_contracts import module_context
from types import SimpleNamespace

ctx = module_context(SimpleNamespace(snakefile=workflow.snakefile, configfile=workflow.configfile), config)
previous = {previous}

rule r0:
    input: previous
    output: ctx.out_dir + '/r0.txt'
    shell: 'touch {{output}}'
"""

RULE = """
rule r{index}:
    input: ctx.out_dir + '/r{before}.txt'
    output: {output}
    shell: 'touch {{output}}'
"""

# (module-file, function) pairs whose cumulative time is reported.
HOTSPOTS = [
    ("composition.py", "include"),
    ("composition.py", "_check_rule_outputs"),
    ("composition.py", "_check_rule_cycles"),
    ("contracts.py", "load_provides"),
    ("contracts.py", "_provides_file"),
]


def generate(base: Path, modules: int, rules: int) -> None:
    (base / "config.yaml").write_text("repository:\n  id: bench\n")
    (base / "Snakefile").write_text(ROOT_SNAKEFILE.format(modules=modules, last=modules - 1))
    for index in range(modules):
        directory = base / "modules" / f"m{index}"
        directory.mkdir(parents=True)
        (directory / "provides.yaml").write_text(f"value: r{rules - 1}.txt\n")
        previous = f"ctx.require('m{index - 1}', 'value')" if index else "[]"
        text = MODULE_SNAKEFILE.format(previous=previous)
        for rule in range(1, rules):
            output = "ctx.out('value')" if rule == rules - 1 else f"ctx.out_dir + '/r{rule}.txt'"
            text += RULE.format(index=rule, before=rule - 1, output=output)
        (directory / "Snakefile").write_text(text)


def cumulative(stats: pstats.Stats, filename: str, function: str) -> tuple[float, int]:
    seconds, calls = 0.0, 0
    for (path, _, name), (_, ncalls, _, ct, _) in stats.stats.items():  # type: ignore[attr-defined]
        if name == function and path.endswith("/snakemake_contracts/" + filename):
            seconds, calls = seconds + ct, calls + ncalls
    return seconds, calls


def yaml_loads(stats: pstats.Stats) -> dict[str, int]:
    """Calls of the YAML loaders made from snakemake_contracts code."""
    counts: dict[str, int] = {}
    for (_, _, name), (_, ncalls, _, _, callers) in stats.stats.items():  # type: ignore[attr-defined]
        if name == "_yaml_load":
            counts["_yaml_load"] = counts.get("_yaml_load", 0) + ncalls
        elif name == "safe_load":
            from_contracts = sum(count[1] if isinstance(count, tuple) else count
                                 for caller, count in callers.items()
                                 if "/snakemake_contracts/" in caller[0])
            if from_contracts:
                counts["yaml.safe_load"] = counts.get("yaml.safe_load", 0) + from_contracts
    return counts


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--modules", "-n", type=int, default=40)
    parser.add_argument("--rules", type=int, default=20)
    parser.add_argument("--keep", type=Path, help="generate here and keep the files")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as scratch:
        base = args.keep or Path(scratch) / "repo"
        base.mkdir(parents=True, exist_ok=True)
        generate(base, args.modules, args.rules)
        profile = Path(scratch) / "out.prof"
        env = dict(os.environ, XDG_CACHE_HOME=str(Path(scratch) / "cache"))
        source = Path(__file__).resolve().parents[1] / "src"
        env["PYTHONPATH"] = str(source) + os.pathsep + env.get("PYTHONPATH", "")
        command = [sys.executable, "-m", "cProfile", "-o", str(profile), "-m", "snakemake", "-n",
                   "--cores", "1", "--profile", "none", "--workflow-profile", "none"]
        result = subprocess.run(command, cwd=base, env=env, text=True, capture_output=True)
        if result.returncode:
            sys.exit(result.stdout + result.stderr)
        stats = pstats.Stats(str(profile))
    print(f"modules={args.modules} rules/module={args.rules} total rules={args.modules * args.rules}")
    for filename, function in HOTSPOTS:
        seconds, calls = cumulative(stats, filename, function)
        print(f"{function:24s} {seconds:8.3f} s cumulative {calls:8d} calls")
    for name, count in sorted(yaml_loads(stats).items()):
        print(f"{name:24s} {count:8d} calls from snakemake_contracts "
              f"(one per provides file would be {args.modules})")
    print(f"{'total (profiled)':24s} {stats.total_tt:8.3f} s")  # type: ignore[attr-defined]


if __name__ == "__main__":
    main()
