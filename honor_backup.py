"""
BG3 Honor Mode Save Backup Watcher (Universal, Windows)

Универсальный скрипт резервного копирования сохранений Baldur's Gate 3:
- Автоматически определяет папки LocalAppData и Документы текущего пользователя Windows.
- При запуске сразу копирует Savegames в Documents\\HonorLow\\<время>\\Savegames.
- Каждые 5 минут проверяет обновления относительно последнего снимка и при изменениях
  создаёт новую копию с текущим временем.
- Отслеживает глобальное нажатие F5 (быстрое сохранение в BG3) и вне очереди ждёт
  обновления Savegames, после чего сразу делает бэкап.

Зависимости: только стандартная библиотека Python 3 (pip install не требуется).
"""

from __future__ import annotations

import argparse
import ctypes
import os
import shutil
import sys
import time
from datetime import datetime
from pathlib import Path

VK_F5 = 0x74
DEFAULT_INTERVAL_SECONDS = 300  # 5 минут
F5_WAIT_TIMEOUT_SECONDS = 25.0  # сколько секунд ждать появления/изменения сейва после F5
STABILITY_SECONDS = 2.0         # сколько секунд файлы должны не меняться перед копированием
POLL_SLEEP_SECONDS = 0.1        # интервал опроса F5 (100 мс, нулевая нагрузка на ЦП)
F5_DEBOUNCE_SECONDS = 2.0       # защита от дребезга/удержания F5


def get_documents_dir() -> Path:
    """Возвращает реальную папку «Документы» текущего пользователя Windows (включая OneDrive)."""
    if sys.platform == "win32":
        try:
            CSIDL_PERSONAL = 5
            SHGFP_TYPE_CURRENT = 0
            buf = ctypes.create_unicode_buffer(260)
            result = ctypes.windll.shell32.SHGetFolderPathW(
                None, CSIDL_PERSONAL, None, SHGFP_TYPE_CURRENT, buf
            )
            if result == 0 and buf.value:
                return Path(buf.value)
        except Exception:
            pass
    return Path.home() / "Documents"


def get_bg3_savegames_dir() -> Path:
    """Возвращает путь к папке Savegames Baldur's Gate 3 для текущего пользователя."""
    local_app_data = os.environ.get("LOCALAPPDATA")
    base = Path(local_app_data) if local_app_data else (Path.home() / "AppData" / "Local")
    return base / "Larian Studios" / "Baldur's Gate 3" / "PlayerProfiles" / "Public" / "Savegames"


def now_str() -> str:
    return datetime.now().strftime("%H:%M:%S")


def folder_timestamp() -> str:
    return datetime.now().strftime("%Y-%m-%d_%H-%M-%S")


def log(msg: str) -> None:
    print(f"[{now_str()}] {msg}", flush=True)


def take_snapshot(save_dir: Path) -> dict[str, tuple[int, int]]:
    """
    Делает снимок состояния папки Savegames:
    {относительный_путь: (размер_в_байтах, время_изменения_нс)}.
    """
    snapshot: dict[str, tuple[int, int]] = {}
    if not save_dir.exists():
        return snapshot

    for root, _dirs, files in os.walk(save_dir):
        root_path = Path(root)
        for filename in files:
            file_path = root_path / filename
            try:
                st = file_path.stat()
            except OSError:
                # Файл мог быть удалён или временно заблокирован игрой во время сохранения
                continue
            rel = file_path.relative_to(save_dir).as_posix()
            snapshot[rel] = (st.st_size, st.st_mtime_ns)
    return snapshot


def wait_until_stable(
    save_dir: Path,
    stable_seconds: float = STABILITY_SECONDS,
    max_wait: float = 30.0,
) -> dict[str, tuple[int, int]]:
    """
    Ждёт, пока файлы в Savegames перестанут меняться в течение stable_seconds,
    чтобы не скопировать недописанный игрой сейв.
    """
    last_snap = take_snapshot(save_dir)
    stable_since = time.monotonic()
    deadline = stable_since + max_wait

    while time.monotonic() < deadline:
        time.sleep(0.5)
        current_snap = take_snapshot(save_dir)
        if current_snap != last_snap:
            last_snap = current_snap
            stable_since = time.monotonic()
        elif time.monotonic() - stable_since >= stable_seconds:
            return current_snap

    return last_snap


def make_backup(save_dir: Path, backup_root: Path, reason: str) -> Path:
    """
    Копирует Savegames в backup_root\\<YYYY-MM-DD_HH-MM-SS>\\Savegames.
    Использует временную папку и переименование, чтобы избежать битых бэкапов.
    """
    backup_root.mkdir(parents=True, exist_ok=True)

    ts = folder_timestamp()
    target_dir = backup_root / ts
    counter = 1
    while target_dir.exists():
        target_dir = backup_root / f"{ts}_{counter}"
        counter += 1

    tmp_dir = backup_root / f".tmp_{target_dir.name}"
    if tmp_dir.exists():
        shutil.rmtree(tmp_dir, ignore_errors=True)

    last_err: Exception | None = None
    for attempt in range(1, 4):
        try:
            shutil.copytree(save_dir, tmp_dir / "Savegames")
            tmp_dir.rename(target_dir)
            log(f"[{reason}] Бэкап сохранён: {target_dir}")
            return target_dir
        except OSError as exc:
            last_err = exc
            shutil.rmtree(tmp_dir, ignore_errors=True)
            if attempt < 3:
                log(f"[{reason}] Файл занят игрой, повторная попытка ({attempt}/3)...")
                time.sleep(1.5)

    raise RuntimeError(f"Не удалось скопировать Savegames после 3 попыток: {last_err}")


def is_f5_pressed() -> bool:
    """Проверяет состояние клавиши F5 на Windows через WinAPI GetAsyncKeyState."""
    if sys.platform != "win32":
        return False
    return bool(ctypes.windll.user32.GetAsyncKeyState(VK_F5) & 0x8000)


def handle_f5_trigger(
    save_dir: Path,
    backup_root: Path,
    baseline: dict[str, tuple[int, int]],
    timeout: float = F5_WAIT_TIMEOUT_SECONDS,
) -> tuple[dict[str, tuple[int, int]], bool]:
    """
    Реагирует на нажатие F5: ждёт обновления Savegames (до timeout сек),
    затем дожидается окончания записи и делает бэкап.
    Возвращает (новый_снимок, был_ли_сделан_бэкап).
    """
    log("[F5] Нажата клавиша F5 — жду обновления Savegames...")
    deadline = time.monotonic() + timeout

    while time.monotonic() < deadline:
        current = take_snapshot(save_dir)
        if current != baseline:
            stable_snap = wait_until_stable(save_dir)
            make_backup(save_dir, backup_root, "F5")
            return stable_snap, True
        time.sleep(0.5)

    log("[F5] Изменений в Savegames не обнаружено — копирование пропущено.")
    return baseline, False


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Автоматический бэкап сохранений Baldur's Gate 3 (таймер + F5)."
    )
    parser.add_argument(
        "--interval",
        type=float,
        default=DEFAULT_INTERVAL_SECONDS,
        help="Интервал проверки в секундах (по умолчанию: 300 = 5 минут).",
    )
    parser.add_argument(
        "--source",
        type=Path,
        default=None,
        help="Путь к папке Savegames (по умолчанию определяется автоматически).",
    )
    parser.add_argument(
        "--dest",
        type=Path,
        default=None,
        help="Путь к папке для бэкапов (по умолчанию: Документы\\HonorLow).",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Сделать только стартовый бэкап и выйти (для проверки).",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    save_dir: Path = args.source if args.source is not None else get_bg3_savegames_dir()
    backup_root: Path = args.dest if args.dest is not None else (get_documents_dir() / "HonorLow")
    interval: float = max(5.0, float(args.interval))

    print("=" * 64)
    print("  BG3 Honor Mode Backup Watcher (HonorLow)")
    print("=" * 64)
    print(f"  Источник : {save_dir}")
    print(f"  Бэкапы   : {backup_root}")
    print(f"  Интервал : {int(interval)} сек. (+ мгновенная реакция на F5)")
    print("  Выход    : Ctrl+C")
    print("=" * 64)

    if not save_dir.exists():
        log(f"Папка Savegames пока не найдена: {save_dir}")
        log("Ожидаю появления папки Savegames...")
        while not save_dir.exists():
            time.sleep(2.0)

    # 1. Стартовый бэкап сразу при запуске
    baseline = wait_until_stable(save_dir, stable_seconds=1.0, max_wait=15.0)
    make_backup(save_dir, backup_root, "Старт")

    if args.once:
        return 0

    next_check = time.monotonic() + interval
    f5_was_down = is_f5_pressed()
    last_f5_time = 0.0

    try:
        while True:
            now = time.monotonic()

            # Проверка глобального нажатия F5 (по переднему фронту + антидребезг)
            f5_down = is_f5_pressed()
            if f5_down and not f5_was_down and (now - last_f5_time >= F5_DEBOUNCE_SECONDS):
                last_f5_time = now
                baseline, did_backup = handle_f5_trigger(save_dir, backup_root, baseline)
                if did_backup:
                    next_check = time.monotonic() + interval
            f5_was_down = f5_down

            # Плановая проверка каждые N минут
            if time.monotonic() >= next_check:
                current = take_snapshot(save_dir)
                if current != baseline:
                    log("[Таймер] Обнаружены изменения в Savegames — жду завершения записи...")
                    stable_snap = wait_until_stable(save_dir)
                    make_backup(save_dir, backup_root, "Таймер")
                    baseline = stable_snap
                else:
                    log("[Таймер] Изменений нет.")
                next_check = time.monotonic() + interval

            time.sleep(POLL_SLEEP_SECONDS)
    except KeyboardInterrupt:
        log("Остановлено пользователем (Ctrl+C).")
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
