from __future__ import annotations

import json
import math
import queue
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

try:
    import tkinter as tk
    from tkinter import filedialog, messagebox, simpledialog, ttk
except ImportError as exc:  # pragma: no cover - tkinter is bundled with normal Windows Python.
    print("Tkinter is required to run this app.")
    raise SystemExit(1) from exc

try:
    from pynput import keyboard, mouse
except ImportError as exc:
    message = (
        "Missing dependency: pynput\n\n"
        "Install it with:\n"
        "    pip install -r requirements.txt\n\n"
        "or:\n"
        "    pip install pynput"
    )
    print(message)
    try:
        root = tk.Tk()
        root.withdraw()
        messagebox.showerror("Dependency missing", message)
        root.destroy()
    except Exception:
        pass
    raise SystemExit(1) from exc


APP_TITLE = "输入脚本录制与运行"
SCRIPT_VERSION = 2
DEFAULT_SCRIPT_DIR = Path("scripts")
DEFAULT_SCRIPT_PREFIX = "input_script"
INVALID_FILENAME_CHARS = set('<>:"/\\|?*')
WINDOWS_RESERVED_NAMES = {
    "CON",
    "PRN",
    "AUX",
    "NUL",
    "COM1",
    "COM2",
    "COM3",
    "COM4",
    "COM5",
    "COM6",
    "COM7",
    "COM8",
    "COM9",
    "LPT1",
    "LPT2",
    "LPT3",
    "LPT4",
    "LPT5",
    "LPT6",
    "LPT7",
    "LPT8",
    "LPT9",
}
RESERVED_HOTKEYS = {
    keyboard.Key.f8,
    keyboard.Key.f9,
    keyboard.Key.f10,
    keyboard.Key.esc,
}


@dataclass
class RecorderOptions:
    record_mouse: bool = True
    record_keyboard: bool = True
    record_moves: bool = True
    min_move_interval: float = 0.02
    min_move_distance: float = 4.0


@dataclass
class PlayerOptions:
    speed: float = 1.0
    repeat: int = 1
    countdown: float = 1.0
    corner_stop: bool = True
    corner_size: int = 8


def now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def timestamp_for_file() -> str:
    return datetime.now().strftime("%Y%m%d_%H%M%S")


def button_to_name(button: Any) -> str:
    return getattr(button, "name", str(button).replace("Button.", ""))


def button_from_name(name: str) -> mouse.Button:
    clean = str(name).replace("Button.", "")
    return getattr(mouse.Button, clean, mouse.Button.left)


def key_to_fields(key: keyboard.Key | keyboard.KeyCode) -> dict[str, Any]:
    if isinstance(key, keyboard.Key):
        return {"key_type": "special", "key": key.name}

    fields: dict[str, Any] = {"key_type": "keycode"}
    char = getattr(key, "char", None)
    vk = getattr(key, "vk", None)
    if char is not None:
        fields["char"] = char
    if vk is not None:
        fields["vk"] = int(vk)
    if char is None and vk is None:
        fields["key"] = str(key)
    return fields


def key_from_event(event: dict[str, Any]) -> keyboard.Key | keyboard.KeyCode:
    if event.get("key_type") == "special":
        return getattr(keyboard.Key, str(event.get("key", "")))

    vk = event.get("vk")
    if vk is not None:
        return keyboard.KeyCode.from_vk(int(vk))

    char = event.get("char")
    if char is not None:
        return keyboard.KeyCode.from_char(str(char))

    key_name = str(event.get("key", "")).replace("Key.", "")
    if key_name:
        return getattr(keyboard.Key, key_name)

    raise ValueError("无法还原键盘事件。")


def key_identity(event: dict[str, Any]) -> str:
    if event.get("key_type") == "special":
        return f"special:{event.get('key')}"
    if event.get("vk") is not None:
        return f"vk:{event.get('vk')}"
    if event.get("char") is not None:
        return f"char:{event.get('char')}"
    return f"key:{event.get('key')}"


def is_reserved_hotkey(key: keyboard.Key | keyboard.KeyCode) -> bool:
    return key in RESERVED_HOTKEYS


def script_dir() -> Path:
    path = DEFAULT_SCRIPT_DIR.resolve()
    path.mkdir(parents=True, exist_ok=True)
    return path


def make_script_path() -> Path:
    base = script_dir() / f"{DEFAULT_SCRIPT_PREFIX}_{timestamp_for_file()}.json"
    if not base.exists():
        return base

    for index in range(2, 1000):
        candidate = base.with_name(f"{base.stem}_{index}{base.suffix}")
        if not candidate.exists():
            return candidate
    raise RuntimeError("无法生成新的脚本文件名。")


def normalize_script_path(value: str) -> Path:
    raw = (value or "").strip()
    if not raw:
        return make_script_path()

    path = Path(raw).expanduser()
    if not path.suffix:
        path = path.with_suffix(".json")
    if not path.is_absolute():
        if path.parent == Path("."):
            path = script_dir() / path
        else:
            path = Path.cwd() / path
    return path.resolve()


def display_path(path: Path) -> str:
    try:
        return str(path.resolve().relative_to(Path.cwd().resolve()))
    except ValueError:
        return str(path)


def normalize_script_filename(raw: str) -> str:
    name = raw.strip()
    if not name:
        raise ValueError("脚本名不能为空。")
    if any(char in INVALID_FILENAME_CHARS for char in name):
        raise ValueError('脚本名不能包含这些字符：< > : " / \\ | ? *')
    if name.endswith(".") or name.endswith(" "):
        raise ValueError("脚本名不能以空格或点结尾。")

    candidate = Path(name)
    if candidate.name != name:
        raise ValueError("这里只能输入文件名，不能输入路径。")

    if not candidate.suffix:
        candidate = candidate.with_suffix(".json")
    elif candidate.suffix.lower() != ".json":
        raise ValueError("脚本文件名只能使用 .json 后缀。")

    if not candidate.stem:
        raise ValueError("脚本名不能为空。")
    if candidate.stem.upper() in WINDOWS_RESERVED_NAMES:
        raise ValueError("这个名称是 Windows 保留名称，不能使用。")
    return candidate.name


def build_script(events: list[dict[str, Any]], screen: tuple[int, int]) -> dict[str, Any]:
    return {
        "version": SCRIPT_VERSION,
        "app": "input-recorder",
        "created_at": now_iso(),
        "screen": {"width": screen[0], "height": screen[1]},
        "event_count": len(events),
        "events": events,
    }


def read_script(path: Path) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    with path.open("r", encoding="utf-8") as file:
        data = json.load(file)

    if isinstance(data, list):
        return data, {"version": 0}
    if not isinstance(data, dict):
        raise ValueError("脚本文件格式不正确：根节点必须是对象或事件数组。")

    events = data.get("events")
    if not isinstance(events, list):
        raise ValueError("脚本文件格式不正确：缺少 events 数组。")
    return events, data


def write_script(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as file:
        json.dump(payload, file, ensure_ascii=False, indent=2)


def event_summary(events: list[dict[str, Any]]) -> tuple[int, int, int]:
    mouse_count = 0
    keyboard_count = 0
    move_count = 0
    for event in events:
        event_type = event.get("type")
        if event_type in {"move", "click", "scroll"}:
            mouse_count += 1
        if event_type == "move":
            move_count += 1
        if event_type == "key":
            keyboard_count += 1
    return mouse_count, keyboard_count, move_count


class InputRecorder:
    def __init__(self, status: Callable[[str], None] | None = None) -> None:
        self.status = status or (lambda _message: None)
        self.options = RecorderOptions()
        self.events: list[dict[str, Any]] = []
        self.mouse_listener: mouse.Listener | None = None
        self.keyboard_listener: keyboard.Listener | None = None
        self.started_at = 0.0
        self.last_event_at = 0.0
        self.last_move_at = 0.0
        self.last_move_pos: tuple[int, int] | None = None
        self.lock = threading.Lock()
        self.recording = False

    def start(self, options: RecorderOptions) -> None:
        if self.recording:
            return
        if not options.record_mouse and not options.record_keyboard:
            raise ValueError("至少需要选择鼠标或键盘录制。")

        self.options = options
        self.events = []
        self.started_at = time.perf_counter()
        self.last_event_at = self.started_at
        self.last_move_at = 0.0
        self.last_move_pos = None
        self.recording = True

        if options.record_mouse:
            self.mouse_listener = mouse.Listener(
                on_move=self._on_move,
                on_click=self._on_click,
                on_scroll=self._on_scroll,
            )
            self.mouse_listener.start()

        if options.record_keyboard:
            self.keyboard_listener = keyboard.Listener(
                on_press=self._on_key_press,
                on_release=self._on_key_release,
            )
            self.keyboard_listener.start()

        self.status("录制已开始")

    def stop(self) -> list[dict[str, Any]]:
        if not self.recording:
            return self.snapshot()

        self.recording = False
        if self.mouse_listener is not None:
            self.mouse_listener.stop()
            self.mouse_listener = None
        if self.keyboard_listener is not None:
            self.keyboard_listener.stop()
            self.keyboard_listener = None
        self.status("录制已停止")
        return self.snapshot()

    def snapshot(self) -> list[dict[str, Any]]:
        with self.lock:
            return [dict(event) for event in self.events]

    def _add_event(self, payload: dict[str, Any]) -> None:
        if not self.recording:
            return

        now = time.perf_counter()
        payload["delay"] = max(0.0, now - self.last_event_at)
        payload["at"] = max(0.0, now - self.started_at)
        self.last_event_at = now

        with self.lock:
            self.events.append(payload)

    def _on_move(self, x: int, y: int) -> None:
        if not self.options.record_moves:
            return

        now = time.perf_counter()
        if self.last_move_at and now - self.last_move_at < self.options.min_move_interval:
            return

        if self.last_move_pos is not None:
            distance = math.dist((x, y), self.last_move_pos)
            if distance < self.options.min_move_distance:
                return

        self.last_move_at = now
        self.last_move_pos = (x, y)
        self._add_event({"type": "move", "x": int(x), "y": int(y)})

    def _on_click(self, x: int, y: int, button: mouse.Button, pressed: bool) -> None:
        self._add_event(
            {
                "type": "click",
                "x": int(x),
                "y": int(y),
                "button": button_to_name(button),
                "pressed": bool(pressed),
            }
        )

    def _on_scroll(self, x: int, y: int, dx: int, dy: int) -> None:
        self._add_event(
            {
                "type": "scroll",
                "x": int(x),
                "y": int(y),
                "dx": int(dx),
                "dy": int(dy),
            }
        )

    def _on_key_press(self, key: keyboard.Key | keyboard.KeyCode) -> None:
        if is_reserved_hotkey(key):
            return
        event = {"type": "key", "pressed": True}
        event.update(key_to_fields(key))
        self._add_event(event)

    def _on_key_release(self, key: keyboard.Key | keyboard.KeyCode) -> None:
        if is_reserved_hotkey(key):
            return
        event = {"type": "key", "pressed": False}
        event.update(key_to_fields(key))
        self._add_event(event)


class InputPlayer:
    def __init__(
        self,
        status: Callable[[str], None] | None = None,
        done: Callable[[bool], None] | None = None,
    ) -> None:
        self.status = status or (lambda _message: None)
        self.done = done or (lambda _stopped: None)
        self.mouse_controller = mouse.Controller()
        self.keyboard_controller = keyboard.Controller()
        self.stop_event = threading.Event()
        self.pause_event = threading.Event()
        self.thread: threading.Thread | None = None
        self.playing = False
        self.held_keys: dict[str, keyboard.Key | keyboard.KeyCode] = {}
        self.held_buttons: dict[str, mouse.Button] = {}

    def play(self, events: list[dict[str, Any]], options: PlayerOptions) -> None:
        if self.playing:
            return
        if not events:
            raise ValueError("没有可运行的事件。")

        self.stop_event.clear()
        self.pause_event.clear()
        self.held_keys.clear()
        self.held_buttons.clear()
        self.playing = True
        self.thread = threading.Thread(
            target=self._run,
            args=([dict(event) for event in events], options),
            daemon=True,
        )
        self.thread.start()

    def stop(self) -> None:
        self.stop_event.set()
        self.pause_event.clear()

    def toggle_pause(self) -> bool:
        if not self.playing:
            return False
        if self.pause_event.is_set():
            self.pause_event.clear()
            self.status("回放已继续")
            return False
        self.pause_event.set()
        self.status("回放已暂停")
        return True

    def _run(self, events: list[dict[str, Any]], options: PlayerOptions) -> None:
        stopped_by_user = False
        try:
            if options.countdown > 0:
                self.status(f"{options.countdown:g} 秒后开始回放")
                if not self._wait(options.countdown, options):
                    stopped_by_user = True
                    return

            repeat = max(1, int(options.repeat))
            for index in range(repeat):
                self.status(f"正在回放第 {index + 1}/{repeat} 次")
                for event in events:
                    delay = float(event.get("delay", 0.0)) / max(options.speed, 0.01)
                    if not self._wait(delay, options):
                        stopped_by_user = True
                        return
                    self._execute(event)
                    if self.stop_event.is_set():
                        stopped_by_user = True
                        return
            self.status("回放完成")
        except Exception as exc:
            stopped_by_user = True
            self.status(f"回放出错：{exc}")
        finally:
            self._release_held_inputs()
            self.playing = False
            self.pause_event.clear()
            self.done(stopped_by_user)

    def _wait(self, seconds: float, options: PlayerOptions) -> bool:
        end_at = time.perf_counter() + max(0.0, seconds)
        while time.perf_counter() < end_at:
            if self.stop_event.is_set() or self._corner_stop_requested(options):
                return False
            while self.pause_event.is_set():
                if self.stop_event.is_set():
                    return False
                time.sleep(0.05)
            remaining = end_at - time.perf_counter()
            time.sleep(min(0.03, max(0.0, remaining)))
        return not self.stop_event.is_set() and not self._corner_stop_requested(options)

    def _execute(self, event: dict[str, Any]) -> None:
        event_type = event.get("type")

        if event_type == "move":
            self.mouse_controller.position = (int(event["x"]), int(event["y"]))
            return

        if event_type == "click":
            self.mouse_controller.position = (int(event["x"]), int(event["y"]))
            button = button_from_name(str(event.get("button", "left")))
            button_id = button_to_name(button)
            if bool(event.get("pressed")):
                self.mouse_controller.press(button)
                self.held_buttons[button_id] = button
            else:
                self.mouse_controller.release(button)
                self.held_buttons.pop(button_id, None)
            return

        if event_type == "scroll":
            self.mouse_controller.position = (int(event["x"]), int(event["y"]))
            self.mouse_controller.scroll(int(event.get("dx", 0)), int(event.get("dy", 0)))
            return

        if event_type == "key":
            key = key_from_event(event)
            identity = key_identity(event)
            if bool(event.get("pressed")):
                self.keyboard_controller.press(key)
                self.held_keys[identity] = key
            else:
                self.keyboard_controller.release(key)
                self.held_keys.pop(identity, None)

    def _release_held_inputs(self) -> None:
        for button in list(self.held_buttons.values()):
            try:
                self.mouse_controller.release(button)
            except Exception:
                pass
        self.held_buttons.clear()

        for key in list(self.held_keys.values()):
            try:
                self.keyboard_controller.release(key)
            except Exception:
                pass
        self.held_keys.clear()

    def _corner_stop_requested(self, options: PlayerOptions) -> bool:
        if not options.corner_stop:
            return False
        try:
            x, y = self.mouse_controller.position
        except Exception:
            return False
        if x <= options.corner_size and y <= options.corner_size:
            self.stop_event.set()
            self.status("检测到鼠标移动到左上角，已紧急停止")
            return True
        return False


class InputScriptApp:
    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.root.title(APP_TITLE)
        self.root.geometry("940x680")
        self.root.minsize(860, 620)

        self.log_queue: queue.Queue[str] = queue.Queue()
        self.events: list[dict[str, Any]] = []
        self.metadata: dict[str, Any] = {}
        self.script_choices: list[Path] = []

        self.recorder = InputRecorder(self.post_log)
        self.player = InputPlayer(self.post_log, self.on_player_done)
        self.hotkey_listener: keyboard.Listener | None = None

        self.path_var = tk.StringVar(value=str(make_script_path()))
        self.script_choice_var = tk.StringVar()
        self.auto_new_file_var = tk.BooleanVar(value=True)
        self.record_mouse_var = tk.BooleanVar(value=True)
        self.record_keyboard_var = tk.BooleanVar(value=True)
        self.record_moves_var = tk.BooleanVar(value=True)
        self.move_interval_var = tk.StringVar(value="20")
        self.move_distance_var = tk.StringVar(value="4")
        self.speed_var = tk.StringVar(value="1.0")
        self.repeat_var = tk.StringVar(value="1")
        self.countdown_var = tk.StringVar(value="1")
        self.corner_stop_var = tk.BooleanVar(value=True)
        self.status_var = tk.StringVar(value="就绪")
        self.stats_var = tk.StringVar(value="事件数：0")

        self._build_ui()
        self.refresh_script_list()
        self._start_hotkeys()
        self._poll_log()
        self.root.protocol("WM_DELETE_WINDOW", self.on_close)

    def _build_ui(self) -> None:
        self.root.columnconfigure(0, weight=1)
        self.root.rowconfigure(5, weight=1)

        path_frame = ttk.LabelFrame(self.root, text="脚本文件")
        path_frame.grid(row=0, column=0, padx=12, pady=(12, 8), sticky="ew")
        path_frame.columnconfigure(1, weight=1)

        ttk.Label(path_frame, text="已有脚本").grid(row=0, column=0, padx=(10, 6), pady=(10, 4), sticky="w")
        self.script_combo = ttk.Combobox(path_frame, textvariable=self.script_choice_var, state="readonly")
        self.script_combo.grid(row=0, column=1, padx=6, pady=(10, 4), sticky="ew")
        self.script_combo.bind("<<ComboboxSelected>>", self.on_script_selected)
        ttk.Button(path_frame, text="刷新", command=self.refresh_script_list).grid(row=0, column=2, padx=4, pady=(10, 4))
        ttk.Button(path_frame, text="新建", command=self.new_script_file).grid(row=0, column=3, padx=4, pady=(10, 4))
        ttk.Button(path_frame, text="加载", command=self.load_current_script).grid(row=0, column=4, padx=4, pady=(10, 4))
        ttk.Button(path_frame, text="重命名", command=self.rename_current_script).grid(row=0, column=5, padx=4, pady=(10, 4))
        ttk.Button(path_frame, text="删除", command=self.delete_current_script).grid(row=0, column=6, padx=(4, 10), pady=(10, 4))

        ttk.Label(path_frame, text="保存路径").grid(row=1, column=0, padx=(10, 6), pady=(4, 10), sticky="w")
        ttk.Entry(path_frame, textvariable=self.path_var).grid(row=1, column=1, padx=6, pady=(4, 10), sticky="ew")
        ttk.Button(path_frame, text="另存为", command=self.save_as_script).grid(row=1, column=2, padx=4, pady=(4, 10))
        ttk.Button(path_frame, text="保存", command=self.save_current_script).grid(row=1, column=3, padx=4, pady=(4, 10))
        ttk.Checkbutton(path_frame, text="录制时自动新建", variable=self.auto_new_file_var).grid(
            row=1, column=4, padx=(4, 10), pady=(4, 10), sticky="w"
        )

        control_frame = ttk.Frame(self.root)
        control_frame.grid(row=1, column=0, padx=12, pady=4, sticky="ew")
        control_frame.columnconfigure((0, 1, 2, 3), weight=1)

        self.record_button = ttk.Button(control_frame, text="开始录制  F8", command=self.toggle_recording)
        self.record_button.grid(row=0, column=0, padx=4, sticky="ew")
        self.play_button = ttk.Button(control_frame, text="运行脚本  F9", command=self.toggle_playback)
        self.play_button.grid(row=0, column=1, padx=4, sticky="ew")
        self.pause_button = ttk.Button(control_frame, text="暂停  F10", command=self.toggle_pause, state="disabled")
        self.pause_button.grid(row=0, column=2, padx=4, sticky="ew")
        self.stop_button = ttk.Button(control_frame, text="紧急停止  Esc", command=self.emergency_stop)
        self.stop_button.grid(row=0, column=3, padx=4, sticky="ew")

        options = ttk.LabelFrame(self.root, text="录制与回放选项")
        options.grid(row=2, column=0, padx=12, pady=8, sticky="ew")
        for column in range(8):
            options.columnconfigure(column, weight=1)

        ttk.Checkbutton(options, text="录制鼠标", variable=self.record_mouse_var).grid(
            row=0, column=0, padx=10, pady=8, sticky="w"
        )
        ttk.Checkbutton(options, text="录制键盘", variable=self.record_keyboard_var).grid(
            row=0, column=1, padx=10, pady=8, sticky="w"
        )
        ttk.Checkbutton(options, text="记录移动", variable=self.record_moves_var).grid(
            row=0, column=2, padx=10, pady=8, sticky="w"
        )
        ttk.Label(options, text="移动采样(ms)").grid(row=0, column=3, padx=(8, 4), sticky="e")
        ttk.Entry(options, textvariable=self.move_interval_var, width=8).grid(row=0, column=4, padx=(0, 8), sticky="w")
        ttk.Label(options, text="最小距离(px)").grid(row=0, column=5, padx=(8, 4), sticky="e")
        ttk.Entry(options, textvariable=self.move_distance_var, width=8).grid(row=0, column=6, padx=(0, 8), sticky="w")
        ttk.Checkbutton(options, text="左上角停止", variable=self.corner_stop_var).grid(
            row=0, column=7, padx=10, pady=8, sticky="w"
        )

        ttk.Label(options, text="速度倍率").grid(row=1, column=0, padx=(10, 4), pady=(0, 10), sticky="e")
        ttk.Entry(options, textvariable=self.speed_var, width=8).grid(row=1, column=1, padx=(0, 8), pady=(0, 10), sticky="w")
        ttk.Label(options, text="循环次数").grid(row=1, column=2, padx=(8, 4), pady=(0, 10), sticky="e")
        ttk.Entry(options, textvariable=self.repeat_var, width=8).grid(row=1, column=3, padx=(0, 8), pady=(0, 10), sticky="w")
        ttk.Label(options, text="开始倒计时(s)").grid(row=1, column=4, padx=(8, 4), pady=(0, 10), sticky="e")
        ttk.Entry(options, textvariable=self.countdown_var, width=8).grid(row=1, column=5, padx=(0, 8), pady=(0, 10), sticky="w")

        status_frame = ttk.Frame(self.root)
        status_frame.grid(row=3, column=0, padx=12, pady=(2, 6), sticky="ew")
        status_frame.columnconfigure(1, weight=1)
        ttk.Label(status_frame, textvariable=self.status_var).grid(row=0, column=0, sticky="w")
        ttk.Label(status_frame, textvariable=self.stats_var).grid(row=0, column=1, sticky="e")

        help_frame = ttk.LabelFrame(self.root, text="热键")
        help_frame.grid(row=4, column=0, padx=12, pady=4, sticky="ew")
        ttk.Label(
            help_frame,
            text="F8 开始/停止录制    F9 运行/停止回放    F10 暂停/继续    Esc 紧急停止",
        ).grid(row=0, column=0, padx=10, pady=8, sticky="w")

        log_frame = ttk.LabelFrame(self.root, text="日志")
        log_frame.grid(row=5, column=0, padx=12, pady=(8, 12), sticky="nsew")
        log_frame.columnconfigure(0, weight=1)
        log_frame.rowconfigure(0, weight=1)

        self.log_text = tk.Text(log_frame, height=12, wrap="word", state="disabled")
        self.log_text.grid(row=0, column=0, sticky="nsew")
        scrollbar = ttk.Scrollbar(log_frame, command=self.log_text.yview)
        scrollbar.grid(row=0, column=1, sticky="ns")
        self.log_text.configure(yscrollcommand=scrollbar.set)

    def _start_hotkeys(self) -> None:
        try:
            self.hotkey_listener = keyboard.Listener(on_press=self._on_hotkey_press)
            self.hotkey_listener.start()
            self.post_log("全局热键已启用")
        except Exception as exc:
            self.post_log(f"全局热键启用失败：{exc}")

    def _on_hotkey_press(self, key: keyboard.Key | keyboard.KeyCode) -> None:
        if key == keyboard.Key.f8:
            self.root.after(0, self.toggle_recording)
        elif key == keyboard.Key.f9:
            self.root.after(0, self.toggle_playback)
        elif key == keyboard.Key.f10:
            self.root.after(0, self.toggle_pause)
        elif key == keyboard.Key.esc:
            self.root.after(0, self.emergency_stop)

    def refresh_script_list(self) -> None:
        paths = set(script_dir().glob("*.json"))
        paths.update(Path.cwd().glob("*.json"))
        self.script_choices = sorted(paths, key=lambda path: path.stat().st_mtime, reverse=True)
        values = [display_path(path) for path in self.script_choices]
        self.script_combo.configure(values=values)

        current = normalize_script_path(self.path_var.get())
        for index, path in enumerate(self.script_choices):
            if path.resolve() == current:
                self.script_combo.current(index)
                return
        self.script_choice_var.set("")

    def on_script_selected(self, _event: tk.Event) -> None:
        index = self.script_combo.current()
        if index < 0 or index >= len(self.script_choices):
            return
        path = self.script_choices[index].resolve()
        self.path_var.set(str(path))
        self.post_log(f"已选择脚本：{path}")

    def new_script_file(self) -> None:
        path = make_script_path()
        self.path_var.set(str(path))
        self.events = []
        self.metadata = {}
        self._update_stats()
        self.script_choice_var.set("")
        self.post_log(f"已新建脚本路径：{path}")

    def save_as_script(self) -> None:
        initial = normalize_script_path(self.path_var.get())
        path = filedialog.asksaveasfilename(
            title="另存为脚本文件",
            defaultextension=".json",
            filetypes=[("JSON script", "*.json"), ("All files", "*.*")],
            initialdir=str(initial.parent),
            initialfile=initial.name,
        )
        if path:
            self.path_var.set(path)
            self.save_current_script()

    def rename_current_script(self) -> None:
        if self.recorder.recording:
            messagebox.showwarning(APP_TITLE, "正在录制，不能重命名脚本。")
            return
        if self.player.playing:
            messagebox.showwarning(APP_TITLE, "正在回放，不能重命名脚本。")
            return

        path = normalize_script_path(self.path_var.get())
        if not path.exists():
            messagebox.showwarning(APP_TITLE, f"脚本文件不存在：\n{path}")
            self.refresh_script_list()
            return
        if path.suffix.lower() != ".json":
            messagebox.showwarning(APP_TITLE, "只能重命名 JSON 脚本文件。")
            return

        raw_name = simpledialog.askstring(
            APP_TITLE,
            "输入新的脚本名称：",
            initialvalue=path.stem,
            parent=self.root,
        )
        if raw_name is None:
            return

        try:
            new_name = normalize_script_filename(raw_name)
        except ValueError as exc:
            messagebox.showwarning(APP_TITLE, str(exc))
            return

        new_path = path.with_name(new_name)
        if new_path == path:
            return
        if new_path.exists():
            messagebox.showwarning(APP_TITLE, f"同名脚本已存在：\n{new_path}")
            return

        try:
            path.rename(new_path)
        except OSError as exc:
            messagebox.showerror(APP_TITLE, f"重命名失败：{exc}")
            self.post_log(f"重命名失败：{exc}")
            return

        self.path_var.set(str(new_path))
        self.post_log(f"已重命名脚本：{path.name} -> {new_path.name}")
        self.refresh_script_list()

    def delete_current_script(self) -> None:
        if self.recorder.recording:
            messagebox.showwarning(APP_TITLE, "正在录制，不能删除脚本。")
            return
        if self.player.playing:
            messagebox.showwarning(APP_TITLE, "正在回放，不能删除脚本。")
            return

        path = normalize_script_path(self.path_var.get())
        if not path.exists():
            messagebox.showwarning(APP_TITLE, f"脚本文件不存在：\n{path}")
            self.refresh_script_list()
            return
        if path.suffix.lower() != ".json":
            messagebox.showwarning(APP_TITLE, "只能删除 JSON 脚本文件。")
            return

        should_delete = messagebox.askyesno(APP_TITLE, f"确定删除这个脚本吗？\n\n{path}")
        if not should_delete:
            return

        try:
            path.unlink()
        except OSError as exc:
            messagebox.showerror(APP_TITLE, f"删除失败：{exc}")
            self.post_log(f"删除失败：{exc}")
            return

        self.events = []
        self.metadata = {}
        self._update_stats()
        self.post_log(f"已删除脚本：{path}")
        self.refresh_script_list()

        if self.script_choices:
            next_path = self.script_choices[0].resolve()
            self.path_var.set(str(next_path))
            self.script_combo.current(0)
        else:
            self.new_script_file()

    def toggle_recording(self) -> None:
        if self.recorder.recording:
            self.stop_recording()
        else:
            self.start_recording()

    def start_recording(self) -> None:
        if self.player.playing:
            self.player.stop()
        try:
            options = self._recorder_options()
        except ValueError as exc:
            messagebox.showwarning(APP_TITLE, str(exc))
            return

        if self.auto_new_file_var.get():
            self.path_var.set(str(make_script_path()))

        self.events = []
        self.metadata = {}
        try:
            self.recorder.start(options)
        except ValueError as exc:
            messagebox.showwarning(APP_TITLE, str(exc))
            return

        self.status_var.set("录制中")
        self.record_button.configure(text="停止录制  F8")
        self.play_button.configure(state="disabled")
        self.post_log("开始录制输入事件")

    def stop_recording(self) -> None:
        self.events = self.recorder.stop()
        self.record_button.configure(text="开始录制  F8")
        self.play_button.configure(state="normal")
        self.status_var.set("录制完成")
        self._update_stats()

        try:
            self.save_current_script(show_message=False)
            self.post_log(f"录制完成，已保存 {len(self.events)} 个事件")
        except Exception as exc:
            messagebox.showerror(APP_TITLE, f"保存失败：{exc}")
            self.post_log(f"保存失败：{exc}")

    def toggle_playback(self) -> None:
        if self.player.playing:
            self.player.stop()
            self.post_log("正在停止回放")
            return
        self.start_playback()

    def start_playback(self) -> None:
        if self.recorder.recording:
            self.stop_recording()

        if not self.events:
            try:
                self.load_current_script(show_message=False)
            except Exception as exc:
                messagebox.showwarning(APP_TITLE, f"无法加载脚本：{exc}")
                return

        try:
            options = self._player_options()
        except ValueError as exc:
            messagebox.showwarning(APP_TITLE, str(exc))
            return

        try:
            self.player.play(self.events, options)
        except Exception as exc:
            messagebox.showwarning(APP_TITLE, str(exc))
            return

        self.status_var.set("回放中")
        self.play_button.configure(text="停止回放  F9")
        self.pause_button.configure(state="normal", text="暂停  F10")
        self.record_button.configure(state="disabled")

    def toggle_pause(self) -> None:
        if not self.player.playing:
            return
        paused = self.player.toggle_pause()
        self.pause_button.configure(text="继续  F10" if paused else "暂停  F10")
        self.status_var.set("已暂停" if paused else "回放中")

    def emergency_stop(self) -> None:
        did_anything = False
        if self.player.playing:
            self.player.stop()
            did_anything = True
        if self.recorder.recording:
            self.stop_recording()
            did_anything = True
        if did_anything:
            self.post_log("已执行紧急停止")

    def on_player_done(self, stopped_by_user: bool) -> None:
        self.root.after(0, lambda: self._finish_playback_ui(stopped_by_user))

    def _finish_playback_ui(self, stopped_by_user: bool) -> None:
        self.play_button.configure(text="运行脚本  F9", state="normal")
        self.pause_button.configure(state="disabled", text="暂停  F10")
        self.record_button.configure(state="normal")
        self.status_var.set("已停止" if stopped_by_user else "回放完成")

    def load_current_script(self, show_message: bool = True) -> None:
        path = normalize_script_path(self.path_var.get())
        events, metadata = read_script(path)
        self.events = events
        self.metadata = metadata
        self.path_var.set(str(path))
        self._update_stats()
        self.refresh_script_list()
        self.post_log(f"已加载脚本：{path}")
        if show_message:
            messagebox.showinfo(APP_TITLE, f"已加载 {len(self.events)} 个事件。")

    def save_current_script(self, show_message: bool = True) -> None:
        path = normalize_script_path(self.path_var.get())
        payload = build_script(self.events, self._screen_size())
        write_script(path, payload)
        self.metadata = payload
        self.path_var.set(str(path))
        self.refresh_script_list()
        self.post_log(f"已保存脚本：{path}")
        if show_message:
            messagebox.showinfo(APP_TITLE, f"已保存 {len(self.events)} 个事件。")

    def _recorder_options(self) -> RecorderOptions:
        interval_ms = self._float_from_var(self.move_interval_var, "移动采样间隔", minimum=0, maximum=1000)
        distance = self._float_from_var(self.move_distance_var, "最小移动距离", minimum=0, maximum=500)
        return RecorderOptions(
            record_mouse=bool(self.record_mouse_var.get()),
            record_keyboard=bool(self.record_keyboard_var.get()),
            record_moves=bool(self.record_moves_var.get()),
            min_move_interval=interval_ms / 1000.0,
            min_move_distance=distance,
        )

    def _player_options(self) -> PlayerOptions:
        return PlayerOptions(
            speed=self._float_from_var(self.speed_var, "速度倍率", minimum=0.05, maximum=20.0),
            repeat=int(self._float_from_var(self.repeat_var, "循环次数", minimum=1, maximum=999)),
            countdown=self._float_from_var(self.countdown_var, "开始倒计时", minimum=0, maximum=60),
            corner_stop=bool(self.corner_stop_var.get()),
        )

    def _float_from_var(
        self,
        variable: tk.StringVar,
        label: str,
        minimum: float,
        maximum: float,
    ) -> float:
        raw = variable.get().strip()
        try:
            value = float(raw)
        except ValueError as exc:
            raise ValueError(f"{label} 必须是数字。") from exc
        if value < minimum or value > maximum:
            raise ValueError(f"{label} 必须在 {minimum:g} 到 {maximum:g} 之间。")
        return value

    def _screen_size(self) -> tuple[int, int]:
        return self.root.winfo_screenwidth(), self.root.winfo_screenheight()

    def _update_stats(self) -> None:
        mouse_count, keyboard_count, move_count = event_summary(self.events)
        self.stats_var.set(
            f"事件数：{len(self.events)}    鼠标：{mouse_count}    键盘：{keyboard_count}    移动：{move_count}"
        )

    def post_log(self, message: str) -> None:
        self.log_queue.put(f"[{datetime.now().strftime('%H:%M:%S')}] {message}")

    def _poll_log(self) -> None:
        try:
            while True:
                message = self.log_queue.get_nowait()
                self.log_text.configure(state="normal")
                self.log_text.insert("end", message + "\n")
                self.log_text.see("end")
                self.log_text.configure(state="disabled")
        except queue.Empty:
            pass

        if self.recorder.recording:
            self.events = self.recorder.snapshot()
            self._update_stats()

        self.root.after(200, self._poll_log)

    def on_close(self) -> None:
        if self.recorder.recording:
            should_stop = messagebox.askyesno(APP_TITLE, "正在录制，是否停止并保存后退出？")
            if not should_stop:
                return
            self.stop_recording()
        if self.player.playing:
            self.player.stop()
        if self.hotkey_listener is not None:
            self.hotkey_listener.stop()
        self.root.destroy()


def main() -> int:
    root = tk.Tk()
    try:
        style = ttk.Style(root)
        if "vista" in style.theme_names():
            style.theme_use("vista")
    except Exception:
        pass

    InputScriptApp(root)
    root.mainloop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
