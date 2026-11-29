from __future__ import annotations

import argparse
import json
from collections.abc import Callable
from pathlib import Path
import sys
from typing import cast

from .contracts import ContractError, list_modules, load_provides, validate_repo
from .composition import RepositoryResolver


def _resolver(args: argparse.Namespace) -> RepositoryResolver:
    root = args.repo_root or Path.cwd()
    configfile = args.configfile
    config: dict[str, object] | None = {} if configfile == "config.yaml" and not (root / configfile).exists() else None
    return RepositoryResolver(root, config, configfile=configfile)


def _cmd_list_modules(args: argparse.Namespace) -> int:
    for module in list_modules(args.repo_root or Path.cwd()):
        print(module)
    return 0


def _cmd_list_keys(args: argparse.Namespace) -> int:
    instance = _resolver(args).locate(args.module)
    data = load_provides(instance.name, instance.repository.root)
    for key in sorted(data):
        print(f"{key}\t{data[key]}")
    return 0


def _cmd_resolve(args: argparse.Namespace) -> int:
    print(_resolver(args).provides(args.module, args.key))
    return 0


def _cmd_inspect(args: argparse.Namespace) -> int:
    resolver = _resolver(args)
    for module in args.modules:
        resolver.request_module(module)
    print(json.dumps(resolver.inspect(), indent=2))
    return 0


def _cmd_validate(args: argparse.Namespace) -> int:
    problems = validate_repo(args.repo_root or Path.cwd())
    try:
        resolver = _resolver(args)
        for name in list_modules(resolver.root.root):
            instance = resolver.request_module(name)
            if (instance.directory / "provides.yaml").exists():
                for key in load_provides(name, instance.repository.root):
                    instance.output(key)
    except (OSError, ValueError, KeyError, ContractError) as exc:
        problems.append(str(exc))
    if problems:
        for problem in problems:
            print(problem, file=sys.stderr)
        return 1
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="snakemake-contracts")
    parser.add_argument("--repo-root", type=Path, default=None)
    parser.add_argument("--configfile", default="config.yaml")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("list-modules")
    p.set_defaults(func=_cmd_list_modules)

    p = sub.add_parser("list-keys")
    p.add_argument("module")
    p.set_defaults(func=_cmd_list_keys)

    p = sub.add_parser("resolve")
    p.add_argument("module")
    p.add_argument("key")
    p.set_defaults(func=_cmd_resolve)

    p = sub.add_parser("validate")
    p.set_defaults(func=_cmd_validate)

    p = sub.add_parser("inspect", help="show selected instances without importing workflows")
    p.add_argument("modules", nargs="+")
    p.set_defaults(func=_cmd_inspect)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    func = cast(Callable[[argparse.Namespace], int], args.func)
    return func(args)


if __name__ == "__main__":
    raise SystemExit(main())
