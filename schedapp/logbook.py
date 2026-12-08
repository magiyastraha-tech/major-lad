"""Журнал программы: что происходило и что сломалось.

Файлы лежат в `Data/Логи`, по одному на день: `2026-12-08.log`. Строка
начинается со времени и вида события — обычное, внимание или ошибка.
Читать можно обычным блокнотом или диктором: строки простые, без
разметки.

Журнал нужен, чтобы разбирать сбои: без него ошибка в собранной
программе исчезает молча — окна консоли нет, а человек видит только,
что «кнопка не работает».

Старые файлы удаляются сами: журнал не должен расти бесконечно. Всё
пишется молча — сбой журнала не имеет права мешать работе.
"""
from __future__ import annotations

import sys
import traceback
from datetime import date, datetime, timedelta
from pathlib import Path

from . import paths

LOG_DIR = "Логи"
KEEP_DAYS = 30
LEVEL_INFO = "СОБЫТИЕ"
LEVEL_WARN = "ВНИМАНИЕ"
LEVEL_ERROR = "ОШИБКА"


def log_dir() -> Path:
    path = paths.data_dir() / LOG_DIR
    path.mkdir(parents=True, exist_ok=True)
    return path


def today_file() -> Path:
    return log_dir() / f"{date.today():%Y-%m-%d}.log"


def write(text: str, level: str = LEVEL_INFO) -> None:
    """Дописать строку в сегодняшний журнал. Ошибок наружу не бывает."""
    try:
        line = f"{datetime.now():%H:%M:%S} {level}: {text}"
        with open(today_file(), "a", encoding="utf-8") as handle:
            handle.write(line + "\n")
            handle.flush()
    except Exception:  # noqa: BLE001 — журнал не мешает работе
        pass


def info(text: str) -> None:
    write(text, LEVEL_INFO)


def warn(text: str) -> None:
    write(text, LEVEL_WARN)


def error(text: str, exc: BaseException | None = None) -> None:
    """Ошибка: текст и, если есть, стек с места сбоя."""
    if exc is not None:
        stack = "".join(traceback.format_exception(
            type(exc), exc, exc.__traceback__)).rstrip()
        text = f"{text}\n{stack}" if text else stack
    write(text, LEVEL_ERROR)


def cleanup() -> None:
    """Убрать журналы старше KEEP_DAYS — и только наши: папка их папка."""
    try:
        limit = date.today() - timedelta(days=KEEP_DAYS)
        for path in log_dir().glob("*.log"):
            try:
                day = datetime.strptime(path.stem, "%Y-%m-%d").date()
            except ValueError:
                continue
            if day < limit:
                path.unlink(missing_ok=True)
    except Exception:  # noqa: BLE001 — уборка не мешает работе
        pass


def setup(version: str, note: str = "") -> None:
    """Отметить запуск и, раз в запуск, почистить старые журналы."""
    cleanup()
    frozen = "да" if getattr(sys, "frozen", False) else "нет"
    info(f"Программа запущена. Версия {version}. Собранная сборка: {frozen}.")
    info(f"Папка программы: {paths.base_dir()}.")
    info(f"Папка данных: {paths.data_dir()}.")
    if note:
        info(note)


def install_excepthook(show) -> None:
    """Писать не пойманные ошибки в журнал и показывать их человеку.

    `show(текст)` — окошко с понятной фразой; его даёт окно программы.
    """
    def hook(exc_type, exc, tb) -> None:
        # Ctrl+C в консоли — не сбой программы.
        if exc_type is KeyboardInterrupt:
            sys.__excepthook__(exc_type, exc, tb)
            return
        text = "".join(traceback.format_exception(exc_type, exc, tb))
        write(f"Не пойманная ошибка.\n{text}", LEVEL_ERROR)
        try:
            show(f"{exc_type.__name__}: {exc}")
        except Exception:  # noqa: BLE001 — окно не должно ронять обработчик
            pass

    sys.excepthook = hook
