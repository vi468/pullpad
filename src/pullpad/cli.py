from __future__ import annotations

import argparse
import getpass
import sys
from pathlib import Path
from typing import Sequence

from . import __version__
from .app import PullpadApp
from .config import (
    Config,
    ConfigError,
    default_config_dir,
    default_config_path,
    default_state_path,
    load_config,
    write_config,
)
from .discovery import discover_repos
from .state import load_state
from .web import (
    DEFAULT_PORT,
    Credentials,
    CredentialsError,
    load_credentials,
    save_credentials,
    serve as serve_web,
)


def _depth(value: str) -> int:
    try:
        number = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("глубина должна быть целым числом") from exc
    if not 0 <= number <= 10:
        raise argparse.ArgumentTypeError("глубина должна быть от 0 до 10")
    return number


def _config_path(value: Path | None) -> Path:
    if value is None:
        return default_config_path()
    return value.expanduser().resolve()


def _port(value: str) -> int:
    try:
        number = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("порт должен быть целым числом") from exc
    if not 0 <= number <= 65535:
        raise argparse.ArgumentTypeError("порт должен быть от 0 до 65535")
    return number


def _init(argv: Sequence[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="pullpad init",
        description=(
            "Сохранить папки с проектами в конфиг Pullpad. "
            "После этого достаточно запускать pullpad без аргументов."
        ),
    )
    parser.add_argument(
        "paths",
        nargs="*",
        help="папки с проектами (по умолчанию текущая папка)",
    )
    parser.add_argument(
        "--depth",
        type=_depth,
        default=1,
        help="на сколько уровней вглубь искать репозитории (по умолчанию 1)",
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=None,
        help="путь к файлу конфигурации",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="перезаписать существующий конфиг",
    )
    args = parser.parse_args(argv)
    config_path = _config_path(args.config)
    if config_path.exists() and not args.force:
        print(
            f"Конфиг уже существует: {config_path}\n"
            "Перезаписать его: pullpad init --force …",
            file=sys.stderr,
        )
        return 1

    raw_paths = args.paths or [str(Path.cwd())]
    paths: list[Path] = []
    for raw in raw_paths:
        path = Path(raw).expanduser().resolve()
        if not path.exists():
            print(f"Папка не найдена: {path}", file=sys.stderr)
            return 2
        if not path.is_dir():
            print(f"Это не папка: {path}", file=sys.stderr)
            return 2
        paths.append(path)

    config = Config(roots=tuple(paths), repos=(), depth=args.depth)
    try:
        write_config(config, config_path)
    except OSError as exc:
        print(f"Не удалось сохранить конфиг {config_path}: {exc}", file=sys.stderr)
        return 2

    found = discover_repos(roots=paths, depth=args.depth)
    print(f"Конфиг сохранён: {config_path}")
    print(f"Найдено репозиториев: {len(found.repos)}")
    for repo in found.repos:
        print(f"  {repo.name} — {repo.path}")
    for warning in found.warnings:
        print(f"  ⚠ {warning}")
    if not found.repos:
        print("Пока ничего не найдено. Проверьте папки или глубину поиска.")
    print("Запуск: pullpad")
    return 0


def _ask_web_credentials(path: Path, *, reset: bool = False) -> Credentials | None:
    if reset:
        print("Pullpad web: новый логин и пароль; прежние сессии перестанут работать.")
    else:
        print("Pullpad web: первый запуск — задай логин и пароль для входа в браузере.")
    default_user = getpass.getuser()
    try:
        username = input(f"Логин [{default_user}]: ").strip() or default_user
        password = getpass.getpass("Пароль: ")
        if not password:
            print("Пустой пароль не подходит.", file=sys.stderr)
            return None
        repeated = getpass.getpass("Ещё раз: ")
        if password != repeated:
            print("Пароли не совпали.", file=sys.stderr)
            return None
    except (EOFError, KeyboardInterrupt):
        print()
        return None
    try:
        credentials = save_credentials(path, username, password)
    except (CredentialsError, ValueError) as exc:
        print(f"Pullpad web: {exc}", file=sys.stderr)
        return None
    print(f"Логин и пароль сохранены: {path}")
    return credentials


def _web(argv: Sequence[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="pullpad web",
        description=(
            "Локальный веб-интерфейс Pullpad. Слушает только 127.0.0.1 и "
            "пускает только после входа по логину и паролю; пути берёт из "
            "конфига или из аргументов, как обычный pullpad."
        ),
    )
    parser.add_argument(
        "paths",
        nargs="*",
        help="папки с репозиториями (или сами репозитории) на этот запуск",
    )
    parser.add_argument(
        "--depth",
        type=_depth,
        default=None,
        help="глубина поиска; по умолчанию из конфига (1)",
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=None,
        help="путь к файлу конфигурации",
    )
    parser.add_argument(
        "--port",
        type=_port,
        default=DEFAULT_PORT,
        help=f"порт на 127.0.0.1 (по умолчанию {DEFAULT_PORT})",
    )
    parser.add_argument(
        "--reset-auth",
        action="store_true",
        help="заново спросить логин и пароль; старые сессии станут недействительны",
    )
    args = parser.parse_args(argv)

    config_path = _config_path(args.config)
    try:
        config = load_config(config_path)
    except ConfigError as exc:
        print(f"Pullpad web: {exc}", file=sys.stderr)
        return 2

    depth = args.depth if args.depth is not None else config.depth
    if args.paths:
        roots = tuple(Path(item).expanduser().resolve() for item in args.paths)
        explicit: tuple[Path, ...] = ()
    else:
        roots = config.roots
        explicit = config.repos
        if not roots and not explicit:
            roots = (Path.cwd().resolve(),)

    found = discover_repos(roots=roots, repos=explicit, depth=depth)
    state_path = default_state_path()
    last_pulled, state_warnings = load_state(state_path)
    warnings = [*state_warnings, *found.warnings]

    if not found.repos:
        print("Pullpad web: git-репозитории не найдены.", file=sys.stderr)
        for warning in warnings:
            print(f"  ⚠ {warning}", file=sys.stderr)
        print(
            "Укажите папку: pullpad web ~/dev\n"
            "Или сохраните её: pullpad init ~/dev",
            file=sys.stderr,
        )
        return 1

    auth_path = default_config_dir() / "web-auth.json"
    try:
        credentials = None if args.reset_auth else load_credentials(auth_path)
    except CredentialsError as exc:
        print(f"Pullpad web: {exc}", file=sys.stderr)
        return 2
    if credentials is None:
        if not sys.stdin.isatty():
            print(
                "Pullpad web: вход ещё не настроен. Запусти pullpad web в терминале, "
                "чтобы один раз задать логин и пароль.",
                file=sys.stderr,
            )
            return 2
        credentials = _ask_web_credentials(auth_path, reset=args.reset_auth)
        if credentials is None:
            return 2

    return serve_web(
        found.repos,
        state_path=state_path,
        last_pulled=last_pulled,
        warnings=warnings,
        port=args.port,
        credentials=credentials,
    )


def main(argv: Sequence[str] | None = None) -> int:
    args_list = list(sys.argv[1:] if argv is None else argv)
    if args_list and args_list[0] == "init":
        return _init(args_list[1:])
    if args_list and args_list[0] == "web":
        return _web(args_list[1:])

    parser = argparse.ArgumentParser(
        prog="pullpad",
        description=(
            "TUI-панель для git pull --ff-only. Без аргументов берёт пути из "
            "конфига, а если конфига нет — ищет репозитории в текущей папке. "
            "Команда «pullpad web» поднимает локальный браузерный интерфейс."
        ),
    )
    parser.add_argument(
        "paths",
        nargs="*",
        help="папки с репозиториями (или сами репозитории) на этот запуск",
    )
    parser.add_argument(
        "--depth",
        type=_depth,
        default=None,
        help="глубина поиска; по умолчанию из конфига (1)",
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=None,
        help="путь к файлу конфигурации",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"pullpad {__version__}",
    )
    args = parser.parse_args(args_list)

    config_path = _config_path(args.config)
    try:
        config = load_config(config_path)
    except ConfigError as exc:
        print(f"Pullpad: {exc}", file=sys.stderr)
        return 2

    depth = args.depth if args.depth is not None else config.depth
    if args.paths:
        roots = tuple(Path(item).expanduser().resolve() for item in args.paths)
        explicit: tuple[Path, ...] = ()
    else:
        roots = config.roots
        explicit = config.repos
        if not roots and not explicit:
            roots = (Path.cwd().resolve(),)

    found = discover_repos(roots=roots, repos=explicit, depth=depth)
    state_path = default_state_path()
    last_pulled, state_warnings = load_state(state_path)
    warnings = [*state_warnings, *found.warnings]

    if not found.repos:
        print("Pullpad: git-репозитории не найдены.", file=sys.stderr)
        for warning in warnings:
            print(f"  ⚠ {warning}", file=sys.stderr)
        print(
            "Укажите папку: pullpad ~/dev\n"
            "Или сохраните её: pullpad init ~/dev",
            file=sys.stderr,
        )
        return 1

    app = PullpadApp(
        found.repos,
        state_path=state_path,
        last_pulled=last_pulled,
        warnings=warnings,
    )
    app.run()
    return 0
