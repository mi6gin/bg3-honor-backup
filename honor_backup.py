"""
BG3 Honor Mode Save Backup Watcher (Universal, Windows)

Универсальный скрипт резервного копирования сохранений Baldur's Gate 3:
- Автоматически запрашивает права администратора (для надёжной отправки F5 в игру).
- Автоматически определяет папки LocalAppData и Документы текущего пользователя Windows.
- При запуске сразу копирует Savegames в Documents\\HonorLow\\<время>\\Savegames.
- Каждые 5 минут проверяет обновления относительно последнего снимка и при изменениях
  создаёт новую копию с текущим временем.
- Каждые 7 минут, когда активно окно игры (bg3.exe / bg3_dx11.exe), сам нажимает F5
  для быстрого сохранения и сразу делает бэкап обновлённого сейва.
- Отслеживает ручное глобальное нажатие F5 и вне очереди делает бэкап.

Зависимости: только стандартная библиотека Python 3 (pip install не требуется).
"""

from __future__ import annotations

import argparse
import ctypes
from ctypes import wintypes
import os
import shutil
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

VK_F5 = 0x74
SCANCODE_F5 = 0x3F
DEFAULT_INTERVAL_SECONDS = 300         # 5 минут (пассивная проверка папки)
DEFAULT_AUTO_F5_SECONDS = 420          # 7 минут (автонажатие F5 в активной игре)
F5_WAIT_TIMEOUT_SECONDS = 25.0         # сколько секунд ждать появления/изменения сейва после F5
STABILITY_SECONDS = 2.0                # сколько секунд файлы должны не меняться перед копированием
POLL_SLEEP_SECONDS = 0.1               # интервал опроса F5 (100 мс, нулевая нагрузка на ЦП)
F5_DEBOUNCE_SECONDS = 2.0              # защита от дребезга/удержания F5
BG3_PROCESS_NAMES = {"bg3.exe", "bg3_dx11.exe"}


# --- WinAPI структуры для SendInput (корректный размер 40 байт на x64) ---
INPUT_KEYBOARD = 1
KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_SCANCODE = 0x0008
ULONG_PTR = ctypes.c_uint64 if ctypes.sizeof(ctypes.c_void_p) == 8 else ctypes.c_uint32


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", wintypes.LONG),
        ("dy", wintypes.LONG),
        ("mouseData", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", wintypes.WORD),
        ("wScan", wintypes.WORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class HARDWAREINPUT(ctypes.Structure):
    _fields_ = [
        ("uMsg", wintypes.DWORD),
        ("wParamL", wintypes.WORD),
        ("wParamH", wintypes.WORD),
    ]


class _INPUT_UNION(ctypes.Union):
    _fields_ = [
        ("mi", MOUSEINPUT),
        ("ki", KEYBDINPUT),
        ("hi", HARDWAREINPUT),
    ]


class INPUT(ctypes.Structure):
    _anonymous_ = ("_u",)
    _fields_ = [
        ("type", wintypes.DWORD),
        ("_u", _INPUT_UNION),
    ]


def is_admin() -> bool:
    """Проверяет, запущен ли процесс с правами администратора Windows."""
    if sys.platform != "win32":
        return True
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def elevate_if_needed() -> None:
    """Перезапускает текущий скрипт с правами администратора через UAC."""
    if sys.platform != "win32" or is_admin():
        return

    script = str(Path(__file__).resolve())
    params = subprocess.list2cmdline([script, *sys.argv[1:]])
    rc = ctypes.windll.shell32.ShellExecuteW(
        None,
        "runas",
        sys.executable,
        params,
        str(Path(script).parent),
        1,  # SW_SHOWNORMAL
    )
    if rc <= 32:
        print(
            f"[ОШИБКА] Не удалось запросить права администратора (код {rc}). "
            "Запустите скрипт от имени администратора вручную.",
            flush=True,
        )
        sys.exit(1)
    sys.exit(0)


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


def get_foreground_process_name() -> str | None:
    """Возвращает имя .exe процесса активного окна Windows (в нижнем регистре)."""
    if sys.platform != "win32":
        return None
    try:
        hwnd = ctypes.windll.user32.GetForegroundWindow()
        if not hwnd:
            return None

        pid = wintypes.DWORD(0)
        ctypes.windll.user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if not pid.value:
            return None

        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        handle = ctypes.windll.kernel32.OpenProcess(
            PROCESS_QUERY_LIMITED_INFORMATION, False, pid.value
        )
        if not handle:
            return None
        try:
            size = wintypes.DWORD(1024)
            buf = ctypes.create_unicode_buffer(size.value)
            ok = ctypes.windll.kernel32.QueryFullProcessImageNameW(
                handle, 0, buf, ctypes.byref(size)
            )
            if ok and buf.value:
                return Path(buf.value).name.lower()
        finally:
            ctypes.windll.kernel32.CloseHandle(handle)
    except Exception:
        return None
    return None


def is_bg3_foreground() -> bool:
    """True, если прямо сейчас активно окно Baldur's Gate 3."""
    proc = get_foreground_process_name()
    return proc in BG3_PROCESS_NAMES


def send_f5_keypress() -> bool:
    """Отправляет физический скан-код нажатия F5 активному окну через WinAPI SendInput."""
    if sys.platform != "win32":
        return False

    down = INPUT(
        type=INPUT_KEYBOARD,
        ki=KEYBDINPUT(wVk=0, wScan=SCANCODE_F5, dwFlags=KEYEVENTF_SCANCODE, time=0, dwExtraInfo=0),
    )
    up = INPUT(
        type=INPUT_KEYBOARD,
        ki=KEYBDINPUT(
            wVk=0,
            wScan=SCANCODE_F5,
            dwFlags=KEYEVENTF_SCANCODE | KEYEVENTF_KEYUP,
            time=0,
            dwExtraInfo=0,
        ),
    )

    sent_down = ctypes.windll.user32.SendInput(1, ctypes.byref(down), ctypes.sizeof(INPUT))
    time.sleep(0.06)
    sent_up = ctypes.windll.user32.SendInput(1, ctypes.byref(up), ctypes.sizeof(INPUT))
    return sent_down == 1 and sent_up == 1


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
    reason: str = "F5",
    timeout: float = F5_WAIT_TIMEOUT_SECONDS,
) -> tuple[dict[str, tuple[int, int]], bool]:
    """
    Ждёт обновления Savegames (до timeout сек), затем дожидается окончания записи
    и делает бэкап. Возвращает (новый_снимок, был_ли_сделан_бэкап).
    """
    log(f"[{reason}] Жду обновления Savegames...")
    deadline = time.monotonic() + timeout

    while time.monotonic() < deadline:
        current = take_snapshot(save_dir)
        if current != baseline:
            stable_snap = wait_until_stable(save_dir)
            make_backup(save_dir, backup_root, reason)
            return stable_snap, True
        time.sleep(0.5)

    log(f"[{reason}] Изменений в Savegames не обнаружено — копирование пропущено.")
    return baseline, False


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Автоматический бэкап сохранений Baldur's Gate 3 (таймер + авто-F5 + ручной F5)."
    )
    parser.add_argument(
        "--interval",
        type=float,
        default=DEFAULT_INTERVAL_SECONDS,
        help="Интервал пассивной проверки папки в секундах (по умолчанию: 300 = 5 минут).",
    )
    parser.add_argument(
        "--auto-f5-interval",
        type=float,
        default=DEFAULT_AUTO_F5_SECONDS,
        help="Интервал автонажатия F5 при активной игре в секундах (по умолчанию: 420 = 7 минут).",
    )
    parser.add_argument(
        "--no-auto-f5",
        action="store_true",
        help="Отключить автоматическое нажатие F5 в игре.",
    )
    parser.add_argument(
        "--no-elevate",
        action="store_true",
        help="Не запрашивать права администратора при запуске.",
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

    if not args.no_elevate and not args.once:
        elevate_if_needed()

    save_dir: Path = args.source if args.source is not None else get_bg3_savegames_dir()
    backup_root: Path = args.dest if args.dest is not None else (get_documents_dir() / "HonorLow")
    interval: float = max(5.0, float(args.interval))
    auto_f5_enabled: bool = not args.no_auto_f5
    auto_f5_interval: float = max(15.0, float(args.auto_f5_interval))

    admin_label = "Администратор" if is_admin() else "Обычный пользователь"
    auto_f5_label = (
        f"каждые {int(auto_f5_interval)} сек. (только когда активна BG3)"
        if auto_f5_enabled
        else "выключен"
    )

    print("=" * 68)
    print("  BG3 Honor Mode Backup Watcher (HonorLow)")
    print("=" * 68)
    print(f"  Права    : {admin_label}")
    print(f"  Источник : {save_dir}")
    print(f"  Бэкапы   : {backup_root}")
    print(f"  Проверка : каждые {int(interval)} сек. (+ мгновенная реакция на F5)")
    print(f"  Авто-F5  : {auto_f5_label}")
    print("  Выход    : Ctrl+C")
    print("=" * 68)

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

    now = time.monotonic()
    next_check = now + interval
    # Считаем время активной игры (накопленные секунды, пока BG3 на переднем плане)
    active_game_seconds = 0.0
    last_loop_tick = now
    was_bg3_active = False

    f5_was_down = is_f5_pressed()
    last_f5_time = 0.0

    try:
        while True:
            now = time.monotonic()
            dt = max(0.0, now - last_loop_tick)
            last_loop_tick = now

            bg3_active = is_bg3_foreground() if auto_f5_enabled else False
            if auto_f5_enabled:
                if bg3_active and not was_bg3_active:
                    log("[Игра] Окно Baldur's Gate 3 активно — таймер авто-F5 идёт.")
                elif not bg3_active and was_bg3_active:
                    log("[Игра] Baldur's Gate 3 не в фокусе — авто-F5 на паузе.")
                was_bg3_active = bg3_active

                if bg3_active:
                    active_game_seconds += dt

            # 1. Проверка ручного глобального нажатия F5
            f5_down = is_f5_pressed()
            if f5_down and not f5_was_down and (now - last_f5_time >= F5_DEBOUNCE_SECONDS):
                last_f5_time = now
                log("[F5] Обнаружено ручное нажатие F5.")
                baseline, did_backup = handle_f5_trigger(save_dir, backup_root, baseline, reason="F5")
                if did_backup:
                    next_check = time.monotonic() + interval
                    active_game_seconds = 0.0
                last_loop_tick = time.monotonic()
            f5_was_down = f5_down

            # 2. Автонажатие F5 раз в 7 минут активной игры
            if auto_f5_enabled and bg3_active and active_game_seconds >= auto_f5_interval:
                active_game_seconds = 0.0
                last_f5_time = time.monotonic()
                log("[Авто-F5] Прошло 7 мин. в игре — отправляю F5 для быстрого сохранения...")
                if send_f5_keypress():
                    f5_was_down = is_f5_pressed()
                    baseline, did_backup = handle_f5_trigger(
                        save_dir, backup_root, baseline, reason="Авто-F5"
                    )
                    if did_backup:
                        next_check = time.monotonic() + interval
                else:
                    log("[Авто-F5] Не удалось отправить F5 через SendInput.")
                last_loop_tick = time.monotonic()

            # 3. Плановая пассивная проверка папки Savegames каждые 5 минут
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
                last_loop_tick = time.monotonic()

            time.sleep(POLL_SLEEP_SECONDS)
    except KeyboardInterrupt:
        log("Остановлено пользователем (Ctrl+C).")
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
