import ctypes
from ctypes import wintypes
import json
import os
import platform
from pathlib import Path
import queue
import re
import shutil
import stat
import subprocess
import tempfile
import threading
import time
import tkinter as tk
from tkinter import ttk, messagebox
import uuid

import psutil


# ---------- Configuration ----------

PLANS = {
    "Gaming": "8c5e7fda-e8bf-4a96-9a85-a6e23a8c635c",
    "Balanced": "381b4222-f694-41f0-9685-ff5bb260df2e",
    "Efficient": "a1841308-3541-4fab-bc81-f71556f20b4a",
}

MODES = {
    "Gaming": "ded574b5-45a0-4f42-8737-46345c09c238",
    "Balanced": "00000000-0000-0000-0000-000000000000",
    "Efficient": "961cc777-2547-4f9d-8174-7d86181b8a7a",
}

DESCRIPTIONS = {
    "Gaming": (
        "Favors performance. May increase heat, fan noise and power use."
    ),
    "Balanced": (
        "Balances performance and energy use for everyday work."
    ),
    "Efficient": (
        "Favors energy savings. May reduce performance."
    ),
}

GUID_RE = (
    r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}"
)

SUBGROUP = "54533251-82be-4824-96c1-47b60b740d00"

CPU_SETTINGS = {
    "minimum": "893dee8e-2bef-41e0-89c6-b55d0929964c",
    "maximum": "bc5038f7-23e0-4960-96da-33abaf5935ec",
    "boost": "be337238-0d82-4146-a960-4f3749d470c7",
}

BACKUP = (
    Path(os.environ.get("LOCALAPPDATA", str(Path.home())))
    / "WindowsOptimizer"
    / "cpu-backups.json"
)


class GUID(ctypes.Structure):
    _fields_ = [
        ("a", ctypes.c_uint32),
        ("b", ctypes.c_uint16),
        ("c", ctypes.c_uint16),
        ("d", ctypes.c_ubyte * 8),
    ]


def make_guid(value):
    return GUID.from_buffer_copy(uuid.UUID(value).bytes_le)


# ---------- Power modes ----------

def powercfg(*args):
    result = subprocess.run(
        ["powercfg.exe", *args],
        capture_output=True,
        text=True,
        errors="replace",
        timeout=20,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )
    if result.returncode:
        raise RuntimeError(
            result.stderr.strip()
            or result.stdout.strip()
            or "Windows could not complete the power request."
        )
    return result.stdout


def base_plan():
    match = re.search(GUID_RE, powercfg("/getactivescheme"))
    if not match:
        raise RuntimeError("Windows returned an unreadable power plan.")
    return match.group().lower()


def overlay(value=None):
    library = ctypes.WinDLL("powrprof.dll")

    if value is None:
        function = library.PowerGetActualOverlayScheme
        value_guid = GUID()
    else:
        function = library.PowerSetActiveOverlayScheme
        value_guid = make_guid(value)

    function.argtypes = [ctypes.POINTER(GUID)]
    function.restype = wintypes.DWORD

    error = function(ctypes.byref(value_guid))
    if error:
        raise ctypes.WinError(error)

    return str(uuid.UUID(bytes_le=bytes(value_guid)))


def snapshot():
    base = base_plan()
    mode = None

    if base == PLANS["Balanced"]:
        try:
            mode = overlay()
        except (OSError, AttributeError):
            pass

    return base, mode


def describe_state(state):
    base, mode = state
    mapping = MODES if mode is not None else PLANS
    value = mode if mode is not None else base

    name = next(
        (name for name, identifier in mapping.items() if identifier == value),
        value,
    )
    return "Active Windows setting: " + name


def apply_mode(name):
    before = snapshot()

    if before[1] is not None:
        overlay(MODES[name])
        expected = (before[0], MODES[name])
    else:
        available = {
            identifier.lower()
            for identifier in re.findall(GUID_RE, powercfg("/list"))
        }

        if PLANS[name] not in available:
            raise RuntimeError(
                f"{name} is unavailable on this PC. "
                "Check Windows Power & battery settings."
            )

        powercfg("/setactive", PLANS[name])
        expected = (PLANS[name], None)

    current = snapshot()

    if before[1] is not None:
        matched = current == expected
    else:
        matched = current[0] == expected[0]

    if not matched:
        raise RuntimeError(
            "Windows reported a different setting. Click Refresh."
        )

    return current


def restore_state(state):
    base, mode = state
    powercfg("/setactive", base)

    if mode is not None:
        overlay(mode)

    current = snapshot()

    if current[0] != base or (
        mode is not None and current[1] != mode
    ):
        raise RuntimeError(
            "Restore could not be verified. Click Refresh."
        )

    return current


# ---------- CPU controls and persistent backups ----------

def read_cpu(plan):
    library = ctypes.WinDLL("powrprof.dll")
    result = {}

    for source in ("AC", "DC"):
        result[source] = {}

        function = getattr(
            library,
            f"PowerRead{source}ValueIndex",
        )
        function.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(GUID),
            ctypes.POINTER(GUID),
            ctypes.POINTER(GUID),
            ctypes.POINTER(ctypes.c_uint32),
        ]
        function.restype = ctypes.c_uint32

        for name, setting in CPU_SETTINGS.items():
            value = ctypes.c_uint32()

            error = function(
                None,
                ctypes.byref(make_guid(plan)),
                ctypes.byref(make_guid(SUBGROUP)),
                ctypes.byref(make_guid(setting)),
                ctypes.byref(value),
            )

            if error and name == "boost":
                continue

            if error:
                raise ctypes.WinError(error)

            result[source][name] = value.value

    return result


def write_cpu(plan, values):
    for source, settings in values.items():
        for name in ("minimum", "maximum", "boost"):
            if name in settings:
                powercfg(
                    f"/set{source.lower()}valueindex",
                    plan,
                    SUBGROUP,
                    CPU_SETTINGS[name],
                    str(settings[name]),
                )

    observed = read_cpu(plan)

    for source, settings in values.items():
        for name, value in settings.items():
            if observed[source].get(name) != value:
                raise RuntimeError(
                    f"Windows did not retain {source} {name}."
                )


def load_backups():
    if not BACKUP.exists():
        return {}

    data = json.loads(BACKUP.read_text(encoding="utf-8"))

    if not isinstance(data, dict):
        raise ValueError("CPU backup file has an invalid format.")

    return data


def save_backup(plan, values):
    data = load_backups()

    if plan in data:
        return

    data[plan] = values
    BACKUP.parent.mkdir(parents=True, exist_ok=True)

    descriptor, filename = tempfile.mkstemp(
        dir=BACKUP.parent,
        suffix=".tmp",
    )

    try:
        with os.fdopen(
            descriptor, "w", encoding="utf-8"
        ) as stream:
            json.dump(data, stream, indent=2)
            stream.flush()
            os.fsync(stream.fileno())

        os.replace(filename, BACKUP)
    finally:
        if os.path.exists(filename):
            os.unlink(filename)


def validate_values(values):
    for source in ("AC", "DC"):
        settings = values[source]
        minimum = settings["minimum"]
        maximum = settings["maximum"]

        if not 0 <= minimum <= maximum <= 100:
            raise ValueError("CPU settings contain invalid processor limits.")

        if "boost" in settings and settings["boost"] not in range(7):
            raise ValueError("CPU settings contain an invalid boost policy.")


def commit_cpu(state, before, desired):
    plan = state[0]
    validate_values(desired)

    if snapshot() != state:
        raise RuntimeError(
            "Power settings changed. Refresh and try again."
        )

    try:
        write_cpu(plan, desired)
        restore_state(state)

    except Exception as error:
        try:
            write_cpu(plan, before)
            restore_state(state)

        except Exception as rollback:
            raise RuntimeError(
                f"CPU change failed: {error}\n"
                f"Rollback also failed: {rollback}\n"
                f"Original settings remain in {BACKUP}"
            ) from error

        raise RuntimeError(
            f"CPU change failed and was rolled back: {error}"
        ) from error


def tune_cpu(ac, dc, boost):
    state = snapshot()
    before = read_cpu(state[0])

    desired = {
        source: dict(values)
        for source, values in before.items()
    }

    for source, maximum in (("AC", ac), ("DC", dc)):
        desired[source]["maximum"] = maximum
        desired[source]["minimum"] = min(
            desired[source]["minimum"], maximum
        )

        if boost != "Keep current":
            if "boost" not in desired[source]:
                raise RuntimeError(
                    f"{source} boost control is unavailable on this PC."
                )

            desired[source]["boost"] = (
                0 if boost == "Disabled" else 1
            )

    validate_values(desired)
    save_backup(state[0], before)
    commit_cpu(state, before, desired)

    return (
        "CPU policy saved and read back successfully. "
        "Hardware behavior depends on Windows and firmware."
    )


def restore_cpu():
    state = snapshot()
    saved = load_backups().get(state[0])

    if saved is None:
        raise RuntimeError(
            "There is no saved CPU backup for the current power plan."
        )

    before = read_cpu(state[0])
    commit_cpu(state, before, saved)

    return "Original CPU policy restored for the current power plan."


# ---------- Temporary-file cleanup ----------

def scan_temp():
    records = []
    cutoff = time.time() - 7 * 86400

    with os.scandir(tempfile.gettempdir()) as entries:
        for entry in entries:
            try:
                info = entry.stat(follow_symlinks=False)
                attributes = getattr(info, "st_file_attributes", 0)

                if (
                    stat.S_ISREG(info.st_mode)
                    and not attributes & 1024
                    and info.st_mtime < cutoff
                ):
                    records.append(
                        (entry.path, info.st_size, info.st_mtime_ns)
                    )

            except OSError:
                continue

    return records


def delete_temp(records):
    removed = 0
    recovered = 0
    skipped = 0
    parent = Path(tempfile.gettempdir()).resolve()

    for filename, size, modified in records:
        try:
            path = Path(filename)
            info = path.lstat()
            attributes = getattr(info, "st_file_attributes", 0)

            if (
                path.parent.resolve() != parent
                or not stat.S_ISREG(info.st_mode)
                or attributes & 1024
                or info.st_size != size
                or info.st_mtime_ns != modified
                or info.st_mtime >= time.time() - 7 * 86400
            ):
                skipped += 1
                continue

            path.unlink()
            removed += 1
            recovered += size

        except OSError:
            skipped += 1

    return (
        f"Deleted {removed} files "
        f"({recovered / 1048576:.1f} MB). Skipped {skipped}."
    )


# ---------- Application management ----------

def windows_api():
    api = ctypes.WinDLL("user32", use_last_error=True)

    signatures = {
        "IsWindowVisible": (
            [wintypes.HWND], wintypes.BOOL
        ),
        "GetWindowTextLengthW": (
            [wintypes.HWND], ctypes.c_int
        ),
        "GetWindowTextW": (
            [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int],
            ctypes.c_int,
        ),
        "GetWindowThreadProcessId": (
            [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)],
            wintypes.DWORD,
        ),
        "PostMessageW": (
            [
                wintypes.HWND,
                wintypes.UINT,
                wintypes.WPARAM,
                wintypes.LPARAM,
            ],
            wintypes.BOOL,
        ),
    }

    for name, (arguments, result) in signatures.items():
        getattr(api, name).argtypes = arguments
        getattr(api, name).restype = result

    return api


def list_apps():
    api = windows_api()

    callback_type = ctypes.WINFUNCTYPE(
        wintypes.BOOL,
        wintypes.HWND,
        wintypes.LPARAM,
    )

    api.EnumWindows.argtypes = [callback_type, wintypes.LPARAM]
    api.EnumWindows.restype = wintypes.BOOL
    apps = []

    @callback_type
    def visit(hwnd, unused):
        if not api.IsWindowVisible(hwnd):
            return True

        length = api.GetWindowTextLengthW(hwnd)

        if length:
            title = ctypes.create_unicode_buffer(length + 1)
            api.GetWindowTextW(hwnd, title, length + 1)

            pid = wintypes.DWORD()
            api.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))

            if pid.value != os.getpid():
                try:
                    process = psutil.Process(pid.value)
                    apps.append(
                        (
                            hwnd,
                            pid.value,
                            process.create_time(),
                            title.value,
                            process.memory_info().rss,
                        )
                    )
                except psutil.Error:
                    pass

        return True

    if not api.EnumWindows(visit, 0):
        raise ctypes.WinError(ctypes.get_last_error())

    return sorted(apps, key=lambda item: item[4], reverse=True)


def close_app(app):
    hwnd, pid, created, title, memory = app

    if psutil.Process(pid).create_time() != created:
        raise RuntimeError(
            "The process changed. Refresh the application list."
        )

    api = windows_api()
    current = wintypes.DWORD()
    api.GetWindowThreadProcessId(hwnd, ctypes.byref(current))

    if current.value != pid:
        raise RuntimeError(
            "The window changed. Refresh the application list."
        )

    # Send the normal Windows close request.
    if not api.PostMessageW(hwnd, 0x0010, 0, 0):
        raise ctypes.WinError(ctypes.get_last_error())

    return (
        "Close request sent. Respond to any save prompts "
        "in that application."
    )


# ---------- Desktop interface ----------

class Optimizer:
    def __init__(self, root):
        self.root = root
        self.events = queue.Queue()
        self.busy = False
        self.original = None
        self.apps = []
        self.buttons = []
        self.samples = []

        self.mode = tk.StringVar(value="Balanced")
        self.review = tk.BooleanVar(value=False)
        self.active = tk.StringVar(
            value="Reading Windows power settings…"
        )
        self.description = tk.StringVar()
        self.status = tk.StringVar(value="Ready")
        self.resources = tk.StringVar()

        self.ac = tk.StringVar(value="100")
        self.dc = tk.StringVar(value="80")
        self.boost = tk.StringVar(value="Keep current")

        root.title("Windows Optimizer • Control Center")
        root.geometry("1040x820")
        root.minsize(940, 760)
        root.configure(bg="#101722")
        root.protocol("WM_DELETE_WINDOW", self.close)

        self.theme()

        outer = ttk.Frame(root, padding=22)
        outer.pack(fill="both", expand=True)

        ttk.Label(
            outer,
            text="Windows Optimizer",
            style="Title.TLabel",
        ).pack(anchor="w")

        ttk.Label(
            outer,
            text="Performance, energy and resource controls",
            style="Muted.TLabel",
        ).pack(anchor="w", pady=(3, 16))

        ttk.Label(
            outer,
            textvariable=self.active,
            style="Accent.TLabel",
            wraplength=940,
        ).pack(anchor="w")

        self.tabs = ttk.Notebook(outer)
        self.tabs.pack(fill="both", expand=True, pady=16)

        self.build_overview(self.page("Overview"))
        self.build_cpu(self.page("CPU controls"))
        self.build_apps(self.page("Applications"))
        self.build_storage(self.page("Storage"))

        ttk.Label(
            outer,
            textvariable=self.status,
            wraplength=940,
        ).pack(anchor="w", pady=8)

        self.logbox = tk.Text(
            outer,
            height=4,
            bg="#172231",
            fg="#c1cedf",
            relief="flat",
            font=("Segoe UI", 10),
            padx=12,
            pady=8,
            wrap="word",
            state="disabled",
        )
        self.logbox.pack(fill="x")

        self.describe()
        root.after(100, self.poll)
        root.after(200, self.monitor)
        self.refresh()

    def theme(self):
        style = ttk.Style()
        style.theme_use("clam")

        style.configure(
            ".",
            font=("Segoe UI", 11),
            background="#101722",
            foreground="#edf2f7",
        )
        style.configure("TFrame", background="#101722")
        style.configure(
            "TLabel",
            background="#101722",
            foreground="#edf2f7",
        )
        style.configure(
            "Title.TLabel", font=("Segoe UI", 25, "bold")
        )
        style.configure(
            "Heading.TLabel", font=("Segoe UI", 16, "bold")
        )
        style.configure("Muted.TLabel", foreground="#a6b5c8")
        style.configure("Accent.TLabel", foreground="#69dfbd")

        style.configure(
            "TButton",
            background="#254538",
            padding=(14, 9),
            borderwidth=0,
        )
        style.map(
            "TButton",
            background=[
                ("active", "#35694e"),
                ("disabled", "#273342"),
            ],
            foreground=[("disabled", "#8794a7")],
        )

        style.configure(
            "TNotebook", background="#101722", borderwidth=0
        )
        style.configure(
            "TNotebook.Tab",
            background="#1d2a3a",
            padding=(18, 10),
        )
        style.map(
            "TNotebook.Tab",
            background=[("selected", "#315b4a")],
        )

        style.configure(
            "TEntry",
            fieldbackground="#1d2a3a",
            foreground="#edf2f7",
        )
        style.configure(
            "TCombobox",
            fieldbackground="#1d2a3a",
            foreground="#edf2f7",
        )
        style.map(
            "TCombobox",
            fieldbackground=[("readonly", "#1d2a3a")],
            foreground=[("readonly", "#edf2f7")],
        )

        style.configure(
            "Treeview",
            background="#172231",
            fieldbackground="#172231",
            foreground="#edf2f7",
            rowheight=32,
            borderwidth=0,
        )
        style.configure(
            "Treeview.Heading",
            background="#243449",
            foreground="#edf2f7",
        )
        style.map(
            "Treeview",
            background=[("selected", "#315b4a")],
        )

    def page(self, name):
        page = ttk.Frame(self.tabs, padding=18)
        self.tabs.add(page, text=name)
        return page

    def button(self, parent, text, command):
        button = ttk.Button(parent, text=text, command=command)
        button.pack(side="left", padx=(0, 8), pady=4)
        self.buttons.append(button)

    def build_overview(self, page):
        ttk.Label(
            page, text="Power profile", style="Heading.TLabel"
        ).pack(anchor="w")

        choices = ttk.Frame(page)
        choices.pack(fill="x", pady=14)

        for name in PLANS:
            ttk.Radiobutton(
                choices,
                text=name,
                variable=self.mode,
                value=name,
                command=self.describe,
            ).pack(side="left", padx=(0, 28))

        ttk.Label(
            page,
            textvariable=self.description,
            wraplength=870,
            style="Muted.TLabel",
        ).pack(anchor="w")

        row = ttk.Frame(page)
        row.pack(fill="x", pady=12)

        self.button(row, "Apply power mode", self.apply)
        self.button(row, "Restore starting power", self.restore)
        self.button(row, "Refresh", self.refresh)

        ttk.Checkbutton(
            page,
            text="Offer cleanup after Gaming or Efficient",
            variable=self.review,
        ).pack(anchor="w")

        ttk.Label(
            page,
            textvariable=self.resources,
            wraplength=870,
        ).pack(anchor="w", pady=14)

        ttk.Label(
            page,
            text=(
                "Last 60 samples · CPU green · RAM blue "
                "· scale 0–100%"
            ),
            style="Muted.TLabel",
        ).pack(anchor="w")

        self.chart = tk.Canvas(
            page,
            height=125,
            bg="#172231",
            highlightthickness=0,
        )
        self.chart.pack(fill="x", pady=8)

    def build_cpu(self, page):
        ttk.Label(
            page,
            text="Processor power policy",
            style="Heading.TLabel",
        ).pack(anchor="w")

        ttk.Label(
            page,
            text=(
                "Set separate maximum processor states for "
                "plugged-in and battery operation. Values are "
                "Windows policy percentages. Boost and firmware "
                "can affect actual frequency."
            ),
            wraplength=870,
            style="Muted.TLabel",
        ).pack(anchor="w", pady=12)

        for label, variable in (
            ("Plugged-in maximum (%)", self.ac),
            ("Battery maximum (%)", self.dc),
        ):
            row = ttk.Frame(page)
            row.pack(fill="x", pady=6)

            ttk.Label(
                row, text=label, width=29
            ).pack(side="left")

            ttk.Entry(
                row, textvariable=variable, width=9
            ).pack(side="left")

        row = ttk.Frame(page)
        row.pack(fill="x", pady=8)

        ttk.Label(
            row, text="CPU boost policy", width=29
        ).pack(side="left")

        ttk.Combobox(
            row,
            textvariable=self.boost,
            state="readonly",
            values=("Keep current", "Enabled", "Disabled"),
            width=20,
        ).pack(side="left")

        actions = ttk.Frame(page)
        actions.pack(fill="x", pady=12)

        self.button(
            actions, "Load mode suggestion", self.suggest
        )
        self.button(
            actions, "Read current CPU values", self.inspect_cpu
        )

        actions = ttk.Frame(page)
        actions.pack(fill="x")

        self.button(
            actions, "Apply CPU controls", self.apply_cpu
        )
        self.button(
            actions,
            "Restore CPU backup",
            lambda: self.run(restore_cpu, self.log),
        )

        ttk.Label(
            page,
            text=(
                "CPU changes apply to the current power plan. "
                "Original CPU values are saved before its first "
                "edit and survive app restarts. Restore starting "
                "power restores the session's plan and power "
                "mode. Restore CPU backup restores that plan's "
                "CPU values."
            ),
            wraplength=870,
            style="Muted.TLabel",
        ).pack(anchor="w", pady=16)

        row = ttk.Frame(page)
        row.pack(fill="x")

        self.button(
            row,
            "Windows graphics settings",
            lambda: self.open_settings(
                "ms-settings:display-advancedgraphics"
            ),
        )
        self.button(
            row,
            "Windows Game Mode",
            lambda: self.open_settings(
                "ms-settings:gaming-gamemode"
            ),
        )

        ttk.Label(
            page,
            text=(
                "Run as administrator if Windows denies "
                "a CPU policy change."
            ),
            style="Muted.TLabel",
        ).pack(anchor="w", pady=12)

    def build_apps(self, page):
        ttk.Label(
            page,
            text="Review memory usage",
            style="Heading.TLabel",
        ).pack(anchor="w")

        ttk.Label(
            page,
            text=(
                "RAM belongs to each window-owning process. "
                "Shared processes may appear multiple times."
            ),
            wraplength=870,
            style="Muted.TLabel",
        ).pack(anchor="w", pady=10)

        self.table = ttk.Treeview(
            page,
            columns=("title", "ram"),
            show="headings",
            height=8,
        )
        self.table.heading("title", text="Application window")
        self.table.heading("ram", text="Process RAM")
        self.table.column("title", width=650)
        self.table.column("ram", width=120)
        self.table.pack(fill="both", expand=True)

        actions = ttk.Frame(page)
        actions.pack(fill="x", pady=12)

        self.button(
            actions, "Refresh applications", self.refresh_apps
        )
        self.button(
            actions, "Close selected window", self.close_selected
        )

    def build_storage(self, page):
        ttk.Label(
            page,
            text="Temporary storage",
            style="Heading.TLabel",
        ).pack(anchor="w")

        ttk.Label(
            page,
            text=(
                "Review files directly inside your user temporary "
                "folder that were last modified more than seven "
                "days ago. You confirm deletion after the scan. "
                "Deletion is permanent. Close applications using "
                "temporary files first."
            ),
            wraplength=870,
            style="Muted.TLabel",
        ).pack(anchor="w", pady=16)

        row = ttk.Frame(page)
        row.pack(fill="x")

        self.button(row, "Scan temporary files", self.cleanup)
        self.button(
            row,
            "Windows storage settings",
            lambda: self.open_settings("ms-settings:storagesense"),
        )

        ttk.Label(
            page,
            text="Disk space updates live on the Overview tab.",
            style="Muted.TLabel",
        ).pack(anchor="w", pady=16)

    # ---------- Background operations ----------

    def log(self, message):
        self.status.set(message)
        self.logbox.configure(state="normal")
        self.logbox.insert("end", message + "\n")
        self.logbox.see("end")
        self.logbox.configure(state="disabled")

    def run(self, work, done):
        if self.busy:
            return

        self.busy = True

        for button in self.buttons:
            button.configure(state="disabled")

        self.status.set("Working…")

        def worker():
            try:
                self.events.put((done, work(), None))
            except Exception as error:
                self.events.put((done, None, str(error)))

        threading.Thread(target=worker, daemon=True).start()

    def poll(self):
        try:
            done, value, error = self.events.get_nowait()
        except queue.Empty:
            self.root.after(100, self.poll)
            return

        self.busy = False

        for button in self.buttons:
            button.configure(state="normal")

        if error:
            self.log(error)
            messagebox.showerror(
                "Request failed", error, parent=self.root
            )
        else:
            try:
                done(value)
            except Exception as problem:
                self.log(str(problem))

        self.root.after(100, self.poll)

    # ---------- Power actions ----------

    def describe(self):
        self.description.set(DESCRIPTIONS[self.mode.get()])

    def show_state(self, state):
        if self.original is None:
            self.original = state

        self.active.set(describe_state(state))
        self.log("Power setting read and verified.")

    def refresh(self):
        self.run(snapshot, self.show_state)

    def apply(self):
        if self.original is None:
            messagebox.showinfo(
                "Refresh required",
                "Read the starting setting first.",
                parent=self.root,
            )
            return

        name = self.mode.get()
        offer = (
            self.review.get()
            and name in {"Gaming", "Efficient"}
        )

        def done(state):
            self.show_state(state)
            if offer:
                self.cleanup()

        self.run(lambda: apply_mode(name), done)

    def restore(self):
        if self.original is None:
            return

        self.run(
            lambda: restore_state(self.original),
            self.show_state,
        )

    # ---------- CPU actions ----------

    def suggest(self):
        suggestions = {
            "Gaming": ("100", "80", "Enabled"),
            "Balanced": ("100", "80", "Keep current"),
            "Efficient": ("70", "50", "Disabled"),
        }

        ac, dc, boost = suggestions[self.mode.get()]
        self.ac.set(ac)
        self.dc.set(dc)
        self.boost.set(boost)

        self.log(
            "Suggestion loaded. Review values, "
            "then choose Apply CPU controls."
        )

    def inspect_cpu(self):
        def read():
            return json.dumps(
                read_cpu(base_plan()),
                indent=2,
            )

        def done(text):
            self.log("Read current CPU policy.")
            messagebox.showinfo(
                "CPU values • AC plugged in • DC battery",
                text,
                parent=self.root,
            )

        self.run(read, done)

    def apply_cpu(self):
        try:
            ac = int(self.ac.get())
            dc = int(self.dc.get())

            if not (1 <= ac <= 100 and 1 <= dc <= 100):
                raise ValueError()

        except ValueError:
            messagebox.showerror(
                "CPU limits",
                "Enter whole numbers from 1 to 100.",
                parent=self.root,
            )
            return

        boost = self.boost.get()

        text = (
            f"Plugged-in maximum: {ac}%\n"
            f"Battery maximum: {dc}%\n"
            f"Boost: {boost}\n\n"
            "Lower limits may slow applications. Boost can "
            "increase heat and energy use. The minimum processor "
            "state will be reduced if needed to fit your maximum."
            "\n\nApply?"
        )

        if messagebox.askyesno(
            "Apply CPU policy?", text, parent=self.root
        ):
            self.run(
                lambda: tune_cpu(ac, dc, boost),
                self.log,
            )

    # ---------- Applications and storage ----------

    def refresh_apps(self):
        def done(apps):
            self.apps = apps
            self.table.delete(*self.table.get_children())

            for index, app in enumerate(apps):
                self.table.insert(
                    "",
                    "end",
                    iid=str(index),
                    values=(
                        app[3],
                        f"{app[4] / 1048576:.0f} MB",
                    ),
                )

            self.log(
                "Application list refreshed. Shared processes "
                "may appear on several rows."
            )

        self.run(list_apps, done)

    def close_selected(self):
        selection = self.table.selection()

        if not selection:
            return

        app = self.apps[int(selection[0])]

        approved = messagebox.askyesno(
            "Close window?",
            (
                f"Ask this window to close?\n\n{app[3]}\n\n"
                "Respond to any save prompts."
            ),
            parent=self.root,
        )

        if approved:
            self.run(lambda: close_app(app), self.log)

    def cleanup(self):
        def preview(records):
            if not records:
                self.log("No eligible temporary files found.")
                return

            size = sum(item[1] for item in records) / 1048576

            text = (
                f"Delete {len(records)} files totaling "
                f"{size:.1f} MB?\n\n"
                "These files are directly inside your temporary "
                "folder and were last modified over seven days "
                "ago.\n\n"
                "Close apps using temporary files first. "
                "Deletion is permanent."
            )

            if messagebox.askyesno(
                "Confirm cleanup", text, parent=self.root
            ):
                self.run(
                    lambda: delete_temp(records),
                    self.log,
                )
            else:
                self.log("Cleanup canceled.")

        self.run(scan_temp, preview)

    def open_settings(self, uri):
        try:
            os.startfile(uri)
        except OSError as error:
            messagebox.showerror(
                "Windows settings",
                str(error),
                parent=self.root,
            )

    # ---------- Live monitoring ----------

    def monitor(self):
        try:
            memory = psutil.virtual_memory()
            cpu = psutil.cpu_percent(interval=None)

            drive = os.environ.get("SystemDrive", "C:") + "\\"
            disk = shutil.disk_usage(drive)

            battery = psutil.sensors_battery()
            supply = "Battery information unavailable"

            if battery is not None:
                source = (
                    "Plugged in"
                    if battery.power_plugged
                    else "On battery"
                )
                supply = (
                    f"{source} · {battery.percent:.0f}% battery"
                )

            self.resources.set(
                f"CPU {cpu:.0f}%   ·   "
                f"RAM {memory.percent:.0f}%   ·   "
                f"{memory.available / 1073741824:.1f} GB available\n"
                f"System drive {disk.free / 1073741824:.1f} GB free"
                f"   ·   {supply}"
            )

            self.samples.append((cpu, memory.percent))
            self.samples = self.samples[-60:]

            self.chart.delete("all")
            width = max(2, self.chart.winfo_width())
            height = 125

            for level in (25, 50, 75):
                y = height - height * level / 100
                self.chart.create_line(
                    0, y, width, y, fill="#29364a"
                )

            for index, color in (
                (0, "#69dfbd"),
                (1, "#80baff"),
            ):
                points = []

                for step, sample in enumerate(self.samples):
                    points.extend(
                        (
                            step * width / 59,
                            height - sample[index] * height / 100,
                        )
                    )

                if len(points) >= 4:
                    self.chart.create_line(
                        *points,
                        fill=color,
                        width=2,
                    )

        except (OSError, psutil.Error) as error:
            self.resources.set(str(error))

        self.root.after(2000, self.monitor)

    def close(self):
        if self.busy:
            messagebox.showinfo(
                "Please wait",
                "Wait for the current operation to finish.",
                parent=self.root,
            )
            return

        self.root.destroy()


# ---------- Start application ----------


# ---------- Extended maintenance ----------

def scan_old_temp_tree():
    root = Path(tempfile.gettempdir()).resolve()
    cutoff = time.time() - 7 * 86400
    pending = [root]
    records = []
    inspected = 0
    skipped = 0

    while pending:
        folder = pending.pop()

        try:
            if (
                folder.is_symlink()
                or getattr(
                    folder.lstat(), "st_file_attributes", 0
                ) & 1024
            ):
                continue

            with os.scandir(folder) as entries:
                for entry in entries:
                    inspected += 1

                    if inspected > 20000:
                        return root, records, skipped, True

                    try:
                        info = entry.stat(follow_symlinks=False)
                        attributes = getattr(
                            info, "st_file_attributes", 0
                        )

                        if attributes & 1024:
                            continue

                        if stat.S_ISDIR(info.st_mode):
                            pending.append(Path(entry.path))

                        elif (
                            stat.S_ISREG(info.st_mode)
                            and info.st_mtime < cutoff
                        ):
                            records.append(
                                (
                                    entry.path,
                                    info.st_size,
                                    info.st_mtime_ns,
                                )
                            )

                    except OSError:
                        skipped += 1

        except OSError:
            skipped += 1

    return root, records, skipped, False


def delete_reviewed_temp(root, records):
    removed = 0
    total = 0
    skipped = 0

    for filename, size, modified in records:
        try:
            path = Path(filename)
            relative = path.relative_to(root)
            parent = root

            for part in relative.parts[:-1]:
                parent = parent / part

                if (
                    parent.is_symlink()
                    or getattr(
                        parent.lstat(), "st_file_attributes", 0
                    ) & 1024
                ):
                    raise ValueError("Redirected directory")

            if not path.resolve().is_relative_to(root):
                raise ValueError("Path changed")

            info = path.lstat()
            attributes = getattr(
                info, "st_file_attributes", 0
            )

            if (
                not stat.S_ISREG(info.st_mode)
                or attributes & 1024
                or info.st_size != size
                or info.st_mtime_ns != modified
                or info.st_mtime >= time.time() - 7 * 86400
            ):
                skipped += 1
                continue

            path.unlink()
            removed += 1
            total += size

        except (OSError, ValueError):
            skipped += 1

    return (
        f"Deleted {removed} files totaling "
        f"{total / 1048576:.1f} MB. "
        f"Skipped {skipped} locked, changed, "
        "or inaccessible files."
    )


def empty_recycle_bin():
    shell = ctypes.WinDLL("shell32.dll")
    function = shell.SHEmptyRecycleBinW

    function.argtypes = [
        wintypes.HWND,
        wintypes.LPCWSTR,
        wintypes.DWORD,
    ]
    function.restype = ctypes.c_long

    # The application asks for confirmation before calling this.
    result = function(None, None, 7)

    if result != 0:
        raise RuntimeError(
            "Windows could not empty the Recycle Bin "
            f"(code 0x{result & 0xffffffff:08X}). "
            "It may already be empty."
        )

    return "Recycle Bin emptied."


class MaintenanceOptimizer(Optimizer):
    def build_storage(self, page):
        ttk.Label(
            page,
            text="Storage maintenance",
            style="Heading.TLabel",
        ).pack(anchor="w")

        ttk.Label(
            page,
            text=(
                "Scan your temporary folder and its subfolders "
                "for files older than seven days. Review and "
                "select files before permanent deletion. "
                "Close applications first."
            ),
            wraplength=850,
            style="Muted.TLabel",
        ).pack(anchor="w", pady=14)

        actions = ttk.Frame(page)
        actions.pack(fill="x")

        self.button(
            actions,
            "Review old temporary files",
            self.cleanup,
        )
        self.button(
            actions,
            "Empty Recycle Bin",
            self.recycle,
        )

        actions = ttk.Frame(page)
        actions.pack(fill="x", pady=12)

        self.button(
            actions,
            "Windows storage settings",
            lambda: self.open_settings(
                "ms-settings:storagesense"
            ),
        )
        self.button(
            actions,
            "Startup applications",
            lambda: self.open_settings(
                "ms-settings:startupapps"
            ),
        )
        self.button(
            actions,
            "Review Windows services",
            self.review_services,
        )

        ttk.Label(
            page,
            text=(
                "Windows services support networking, security, "
                "audio, drivers and installed software. Review "
                "dependencies before changing service settings."
            ),
            wraplength=850,
            style="Muted.TLabel",
        ).pack(anchor="w", pady=16)

    def review_services(self):
        try:
            subprocess.Popen(
                ["mmc.exe", "services.msc"]
            )
        except OSError as error:
            messagebox.showerror(
                "Services",
                str(error),
                parent=self.root,
            )

    def build_apps(self, page):
        super().build_apps(page)

        self.table.configure(selectmode="extended")
        self.buttons[-1].configure(
            text="Close selected windows"
        )

        ttk.Label(
            page,
            text=(
                "Use Ctrl or Shift to select several windows. "
                "Closing applications can release RAM after "
                "their processes exit. Respond to any save prompts."
            ),
            wraplength=850,
            style="Muted.TLabel",
        ).pack(anchor="w", pady=8)

    def close_selected(self):
        selection = self.table.selection()

        if not selection:
            messagebox.showinfo(
                "Select applications",
                "Select the windows you have finished using first.",
                parent=self.root,
            )
            return

        apps = [
            self.apps[int(item)]
            for item in selection
        ]

        names = "\n".join(
            app[3] for app in apps[:12]
        )

        if len(apps) > 12:
            names += f"\n…and {len(apps) - 12} more."

        approved = messagebox.askyesno(
            "Close selected windows?",
            (
                f"Send normal close requests to {len(apps)} "
                f"windows?\n\n{names}\n\n"
                "Save your work and respond to application prompts."
            ),
            parent=self.root,
        )

        if not approved:
            return

        before = psutil.virtual_memory().available

        def work():
            sent = 0
            failures = []

            for app in apps:
                try:
                    close_app(app)
                    sent += 1
                except Exception as error:
                    failures.append(
                        f"{app[3]}: {error}"
                    )

            result = f"Sent {sent} close requests."

            if failures:
                result += "\n" + "\n".join(failures)

            return result

        def done(result):
            self.log(result)
            self.root.after(
                4000,
                lambda: self.report_memory(before),
            )

        self.run(work, done)

    def report_memory(self, before):
        available = psutil.virtual_memory().available
        change = (available - before) / 1048576

        self.log(
            f"Available RAM: "
            f"{available / 1073741824:.2f} GB. "
            f"Change since close requests: {change:+.0f} MB. "
            "Other system activity also affects this measurement."
        )

    def recycle(self):
        approved = messagebox.askyesno(
            "Permanently empty Recycle Bin?",
            (
                "Permanently delete this user's Recycle Bin "
                "contents on all drives? This cannot be undone "
                "through this app."
            ),
            parent=self.root,
        )

        if approved:
            self.run(empty_recycle_bin, self.log)

    def cleanup(self):
        def preview(result):
            root, records, skipped, limited = result

            if not records:
                self.log(
                    "No eligible old files found. "
                    f"Skipped {skipped} entries. "
                    f"Scan limit reached: {limited}."
                )
                return

            window = tk.Toplevel(self.root)
            window.title("Review temporary files")
            window.geometry("900x530")
            window.transient(self.root)
            window.grab_set()

            ttk.Label(
                window,
                text=(
                    f"{len(records)} candidate files. "
                    f"Skipped {skipped} entries. "
                    f"Scan limit reached: {limited}.\n"
                    "File age is a cleanup heuristic. "
                    "Review your selections."
                ),
                wraplength=860,
                padding=12,
            ).pack(anchor="w")

            table = ttk.Treeview(
                window,
                columns=("file", "size"),
                show="headings",
                selectmode="extended",
            )
            table.heading(
                "file",
                text="Temporary file",
            )
            table.heading(
                "size",
                text="Size (MB)",
            )
            table.column("file", width=720)
            table.column("size", width=100)

            table.pack(
                fill="both",
                expand=True,
                padx=12,
            )

            for index, record in enumerate(records):
                table.insert(
                    "",
                    "end",
                    iid=str(index),
                    values=(
                        str(
                            Path(record[0]).relative_to(root)
                        ),
                        f"{record[1] / 1048576:.2f}",
                    ),
                )

            def remove():
                chosen = [
                    records[int(item)]
                    for item in table.selection()
                ]

                if not chosen:
                    return

                total = sum(
                    item[1] for item in chosen
                ) / 1048576

                approved = messagebox.askyesno(
                    "Confirm permanent deletion",
                    (
                        f"Delete {len(chosen)} selected files "
                        f"totaling {total:.1f} MB?"
                    ),
                    parent=window,
                )

                if approved:
                    window.destroy()
                    self.run(
                        lambda: delete_reviewed_temp(
                            root, chosen
                        ),
                        self.log,
                    )

            buttons = ttk.Frame(
                window,
                padding=12,
            )
            buttons.pack(fill="x")

            ttk.Button(
                buttons,
                text="Select all",
                command=lambda: table.selection_set(
                    table.get_children()
                ),
            ).pack(side="left")

            ttk.Button(
                buttons,
                text="Delete selected files",
                command=remove,
            ).pack(side="left", padx=8)

            ttk.Button(
                buttons,
                text="Cancel",
                command=window.destroy,
            ).pack(side="right")

        self.run(scan_old_temp_tree, preview)

if __name__ == "__main__":
    if platform.system() != "Windows":
        raise SystemExit("This application requires Windows.")

    kernel = ctypes.WinDLL(
        "kernel32",
        use_last_error=True,
    )
    kernel.CreateMutexW.argtypes = [
        ctypes.c_void_p,
        ctypes.c_int,
        ctypes.c_wchar_p,
    ]
    kernel.CreateMutexW.restype = ctypes.c_void_p
    kernel.CloseHandle.argtypes = [ctypes.c_void_p]

    handle = kernel.CreateMutexW(
        None,
        False,
        "Local\\WindowsOptimizerPro",
    )

    if not handle:
        raise ctypes.WinError(ctypes.get_last_error())

    already_running = ctypes.get_last_error() == 183

    if already_running:
        kernel.CloseHandle(handle)
        raise SystemExit("Windows Optimizer is already open.")

    try:
        root = tk.Tk()
        MaintenanceOptimizer(root)
        root.mainloop()
    finally:
        kernel.CloseHandle(handle)