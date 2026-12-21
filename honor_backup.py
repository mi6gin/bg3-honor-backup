"""
BG3 Honor Mode Save Backup Watcher (Universal, Windows)

Универсальный скрипт резервного копирования сохранений Baldur's Gate 3:
- Автоматически запрашивает права администратора (для надёжной отправки F5 в игру).
- Автоматически определяет папки LocalAppData и Документы текущего пользователя Windows.
- При запуске сразу копирует Savegames в Documents\\HonorLow\\<время>\\Savegames.
- Каждые 5 минут проверяет обновления относительно последнего снимка и при изменениях
  создаёт новую копию с текущим временем.
- Каждые 5 минут, когда активно окно игры (bg3.exe / bg3_dx11.exe), сам нажимает F5
  для быстрого сохранения и сразу делает бэкап обновлённого сейва.
- Мгновенно перехватывает ручное нажатие F5 через WinAPI WH_KEYBOARD_LL и вне очереди
  делает бэкап.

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
import threading
import time
from datetime import datetime
from pathlib import Path

VK_F5 = 0x74
SCANCODE_F5 = 0x3F
DEFAULT_INTERVAL_SECONDS = 300         # 5 минут (пассивная проверка папки)
DEFAULT_AUTO_F5_SECONDS = 300          # 5 минут (автонажатие F5 в активной игре)
F5_WAIT_TIMEOUT_SECONDS = 25.0         # сколько секунд ждать появления/изменения сейва после F5
STABILITY_SECONDS = 2.0                # сколько секунд файлы должны не меняться перед копированием
POLL_SLEEP_SECONDS = 0.05              # шаг основного цикла (50 мс)
F5_DEBOUNCE_SECONDS = 2.0              # защита от дребезга/удержания F5
BG3_PROCESS_NAMES = {"bg3.exe", "bg3_dx11.exe"}


# --- WinAPI структуры для SendInput (корректный размер 40 байт на x64) и WH_KEYBOARD_LL ---
INPUT_KEYBOARD = 1
KEYEVENTF_KEYUP = 0x0002
WH_KEYBOARD_LL = 13
WM_KEYDOWN = 0x0100
WM_SYSKEYDOWN = 0x0104
LLKHF_INJECTED = 0x10

ULONG_PTR = ctypes.c_uint64 if ctypes.sizeof(ctypes.c_void_p) == 8 else ctypes.c_uint32
LRESULT = ctypes.c_int64 if ctypes.sizeof(ctypes.c_void_p) == 8 else ctypes.c_int32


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


class KBDLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [
        ("vkCode", wintypes.DWORD),
        ("scanCode", wintypes.DWORD),
        ("flags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


HOOKPROC = ctypes.WINFUNCTYPE(LRESULT, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM)

if sys.platform == "win32":
    _user32 = ctypes.windll.user32
    _user32.SetWindowsHookExW.argtypes = [ctypes.c_int, HOOKPROC, wintypes.HINSTANCE, wintypes.DWORD]
    _user32.SetWindowsHookExW.restype = wintypes.HHOOK
    _user32.CallNextHookEx.argtypes = [wintypes.HHOOK, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM]
    _user32.CallNextHookEx.restype = LRESULT
    _user32.UnhookWindowsHookEx.argtypes = [wintypes.HHOOK]
    _user32.UnhookWindowsHookEx.restype = wintypes.BOOL
    _user32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
    _user32.GetMessageW.restype = wintypes.BOOL
    _user32.PostThreadMessageW.argtypes = [wintypes.DWORD, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    _user32.PostThreadMessageW.restype = wintypes.BOOL


class GlobalF5Listener:
    """
    Поток с системным хуком WH_KEYBOARD_LL: мгновенно ловит любое физическое
    нажатие F5 (даже очень короткое), игнорируя программные нажатия SendInput.
    """

    def __init__(self) -> None:
        self.event = threading.Event()
        self._ready = threading.Event()
        self._thread_id: int | None = None
        self._thread: threading.Thread | None = None
        self._hook_ok = False
        self._callback_ref: HOOKPROC | None = None

    def start(self) -> bool:
        if sys.platform != "win32":
            return False
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()
        self._ready.wait(timeout=2.0)
        return self._hook_ok

    def _run(self) -> None:
        self._thread_id = ctypes.windll.kernel32.GetCurrentThreadId()

        def _proc(nCode: int, wParam: int, lParam: int) -> int:
            if nCode >= 0 and wParam in (WM_KEYDOWN, WM_SYSKEYDOWN):
                kb = ctypes.cast(lParam, ctypes.POINTER(KBDLLHOOKSTRUCT)).contents
                if kb.vkCode == VK_F5 and not (kb.flags & LLKHF_INJECTED):
                    self.event.set()
            return _user32.CallNextHookEx(None, nCode, wParam, lParam)

        self._callback_ref = HOOKPROC(_proc)
        hook = _user32.SetWindowsHookExW(WH_KEYBOARD_LL, self._callback_ref, None, 0)
        self._hook_ok = bool(hook)
        self._ready.set()
        if not hook:
            return

        msg = wintypes.MSG()
        try:
            while _user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                pass
        finally:
            _user32.UnhookWindowsHookEx(hook)

    def stop(self) -> None:
        if sys.platform == "win32" and self._thread_id is not None:
            WM_QUIT = 0x0012
            _user32.PostThreadMessageW(self._thread_id, WM_QUIT, 0, 0)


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
    """Отправляет нажатие F5 (виртуальный код + аппаратный скан-код) через WinAPI SendInput."""
    if sys.platform != "win32":
        return False

    down = INPUT(
        type=INPUT_KEYBOARD,
        ki=KEYBDINPUT(wVk=VK_F5, wScan=SCANCODE_F5, dwFlags=0, time=0, dwExtraInfo=0),
    )
    up = INPUT(
        type=INPUT_KEYBOARD,
        ki=KEYBDINPUT(wVk=VK_F5, wScan=SCANCODE_F5, dwFlags=KEYEVENTF_KEYUP, time=0, dwExtraInfo=0),
    )

    sent_down = ctypes.windll.user32.SendInput(1, ctypes.byref(down), ctypes.sizeof(INPUT))
    time.sleep(0.08)
    sent_up = ctypes.windll.user32.SendInput(1, ctypes.byref(up), ctypes.sizeof(INPUT))
    return sent_down == 1 and sent_up == 1


_status_line_active = False


def now_str() -> str:
    return datetime.now().strftime("%H:%M:%S")


def folder_timestamp() -> str:
    return datetime.now().strftime("%Y-%m-%d_%H-%M-%S")


def format_mmss(seconds: float) -> str:
    total = max(0, int(round(seconds)))
    mins, secs = divmod(total, 60)
    return f"{mins:02d}:{secs:02d}"


def clear_status_line() -> None:
    global _status_line_active
    if _status_line_active:
        print("\r" + " " * 90 + "\r", end="", flush=True)
        _status_line_active = False


def render_status_line(bg3_active: bool, auto_f5_left: float | None, check_left: float) -> None:
    global _status_line_active
    bg3_text = "АКТИВНА" if bg3_active else "на паузе"
    if auto_f5_left is None:
        f5_text = "выкл"
    else:
        f5_text = f"через {format_mmss(auto_f5_left)}"
    line = (
        f"[{now_str()}] BG3: {bg3_text:<8} | "
        f"Авто-F5: {f5_text:<11} | "
        f"Проверка папки: через {format_mmss(check_left)}"
    )
    print(f"\r{line:<90}", end="", flush=True)
    _status_line_active = True


def log(msg: str) -> None:
    clear_status_line()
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
        help="Интервал автонажатия F5 при активной игре в секундах (по умолчанию: 300 = 5 минут).",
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
    print(f"  Проверка : каждые {int(interval)} сек. (+ мгновенный перехват F5)")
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

    f5_listener = GlobalF5Listener()
    if f5_listener.start():
        log("[Хук] Глобальный перехват F5 активен.")
    else:
        log("[Хук] Внимание: не удалось установить хук клавиатуры F5.")

    now = time.monotonic()
    next_check = now + interval
    active_game_seconds = 0.0
    last_loop_tick = now
    last_status_render = 0.0
    was_bg3_active = False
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

            # Обновление живого таймера в консоли раз в секунду
            if now - last_status_render >= 1.0:
                auto_left = (auto_f5_interval - active_game_seconds) if auto_f5_enabled else None
                render_status_line(bg3_active, auto_left, next_check - now)
                last_status_render = now

            # 1. Мгновенная реакция на физическое нажатие F5 (через WH_KEYBOARD_LL)
            if f5_listener.event.is_set():
                f5_listener.event.clear()
                if now - last_f5_time >= F5_DEBOUNCE_SECONDS:
                    last_f5_time = now
                    log("[F5] Обнаружено ручное нажатие F5.")
                    baseline, did_backup = handle_f5_trigger(
                        save_dir, backup_root, baseline, reason="F5"
                    )
                    if did_backup:
                        next_check = time.monotonic() + interval
                        active_game_seconds = 0.0
                    f5_listener.event.clear()
                    last_loop_tick = time.monotonic()

            # 2. Автонажатие F5 раз в auto_f5_interval активной игры
            if auto_f5_enabled and bg3_active and active_game_seconds >= auto_f5_interval:
                active_game_seconds = 0.0
                last_f5_time = time.monotonic()
                log(
                    f"[Авто-F5] Прошло {format_mmss(auto_f5_interval)} в игре — "
                    "отправляю F5 для быстрого сохранения..."
                )
                if send_f5_keypress():
                    baseline, did_backup = handle_f5_trigger(
                        save_dir, backup_root, baseline, reason="Авто-F5"
                    )
                    if did_backup:
                        next_check = time.monotonic() + interval
                else:
                    log("[Авто-F5] Не удалось отправить F5 через SendInput.")
                f5_listener.event.clear()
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
    finally:
        f5_listener.stop()


if __name__ == "__main__":
    raise SystemExit(main())
