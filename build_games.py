from pathlib import Path
import ast
import re


ADDITION = r'''
# ---------- Game profiles, measurements and tray ----------

import csv
from collections import deque
from datetime import datetime
from tkinter import filedialog


GAME_DATA = (
    Path(os.environ.get("LOCALAPPDATA", str(Path.home())))
    / "WindowsOptimizer"
)
PROFILE_FILE = GAME_DATA / "game-profiles.json"
RECOVERY_FILE = GAME_DATA / "game-recovery.json"


def save_game_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)

    descriptor, temporary = tempfile.mkstemp(
        dir=path.parent,
        suffix=".tmp",
    )

    try:
        with os.fdopen(
            descriptor, "w", encoding="utf-8"
        ) as stream:
            json.dump(value, stream, indent=2)
            stream.flush()
            os.fsync(stream.fileno())

        os.replace(temporary, path)

    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def read_game_json(path, fallback):
    if not path.exists():
        return fallback

    return json.loads(
        path.read_text(encoding="utf-8")
    )


def restore_game_session(session):
    state = restore_state(
        tuple(session["previous"])
    )
    RECOVERY_FILE.unlink(missing_ok=True)
    return state


def start_game_session(executable, profile, game_names):
    session = {
        "game": executable,
        "previous": list(snapshot()),
    }

    # Save recovery information before changing Windows settings.
    save_game_json(RECOVERY_FILE, session)
    warnings = []

    try:
        state = apply_mode(profile["mode"])

    except Exception as error:
        try:
            restore_game_session(session)
            return (
                None,
                None,
                f"Profile failed and power was restored: {error}",
            )

        except Exception as recovery:
            return (
                session,
                None,
                f"Profile failed: {error}. "
                f"Recovery required: {recovery}",
            )

    protected = {
        "explorer.exe",
        "dwm.exe",
        "taskmgr.exe",
        "sihost.exe",
        "shellexperiencehost.exe",
        "startmenuexperiencehost.exe",
        "applicationframehost.exe",
        "securityhealthsystray.exe",
    } | set(game_names)

    requested = set(profile["close"]) - protected

    try:
        for app in list_apps():
            try:
                process = psutil.Process(app[1])

                if process.create_time() != app[2]:
                    continue

                if process.name().casefold() in requested:
                    close_app(app)

            except (psutil.Error, OSError, RuntimeError) as error:
                warnings.append(str(error))

    except Exception as error:
        warnings.append(str(error))

    message = f"Profile active for {executable}."

    if warnings:
        message += (
            " Some close requests failed: "
            + "; ".join(warnings[:3])
        )

    return session, state, message


class GameOptimizer(BASE_CLASS):
    def __init__(self, root):
        super().__init__(root)

        self.profiles = {}
        self.session = None
        self.recovery_pending = False

        self.auto = tk.BooleanVar(value=False)
        self.exe = tk.StringVar()
        self.profile_mode = tk.StringVar(value="Gaming")
        self.close_names = tk.StringVar()
        self.game_status = tk.StringVar(
            value="Automatic profiles are off."
        )

        self.measurements = deque(maxlen=3600)
        self.recording = False
        self.measure_status = tk.StringVar(
            value="Recording stopped."
        )
        self.previous_sample = None

        self.tray = None
        self.tray_events = queue.Queue()
        self.quitting = False
        self.closed = False

        try:
            self.profiles = read_game_json(
                PROFILE_FILE, {}
            )

            if not isinstance(self.profiles, dict):
                raise ValueError(
                    "Profile file must contain an object."
                )

            for name, profile in self.profiles.items():
                if (
                    not isinstance(name, str)
                    or profile["mode"] not in PLANS
                ):
                    raise ValueError("Invalid game profile.")

                if (
                    not isinstance(profile["close"], list)
                    or not all(
                        isinstance(item, str)
                        for item in profile["close"]
                    )
                ):
                    raise ValueError(
                        "Invalid background-app rules."
                    )

            self.session = read_game_json(
                RECOVERY_FILE, None
            )
            self.recovery_pending = (
                self.session is not None
            )

        except Exception as error:
            self.profiles = {}
            self.game_status.set(
                f"Configuration error: {error}"
            )
            self.log(
                f"Check files in {GAME_DATA}: {error}"
            )

        self.build_games(
            self.page("Game profiles")
        )
        self.build_measurements(
            self.page("Measurements")
        )

        self.root.title(
            "Windows Optimizer • Gaming Control Center"
        )
        self.root.geometry("1160x850")

        self.setup_tray()

        self.root.after(1500, self.watch_games)
        self.root.after(1000, self.measure_tick)
        self.root.after(250, self.tray_tick)

        if self.recovery_pending:
            self.game_status.set(
                "An unfinished session was found. "
                "Click Stop / recover power."
            )

    # ---------- Profile editor ----------

    def build_games(self, page):
        ttk.Label(
            page,
            text="Automatic game profiles",
            style="Heading.TLabel",
        ).pack(anchor="w")

        ttk.Label(
            page,
            text=(
                "Use the exact game process name, such as game.exe. "
                "Find it in Task Manager → Details. "
                "Save one profile per executable."
            ),
            wraplength=980,
            style="Muted.TLabel",
        ).pack(anchor="w", pady=10)

        self.profile_picker = ttk.Combobox(
            page,
            textvariable=self.exe,
            values=list(self.profiles),
        )
        self.profile_picker.pack(
            fill="x", pady=6
        )
        self.profile_picker.bind(
            "<<ComboboxSelected>>",
            self.load_profile,
        )

        ttk.Combobox(
            page,
            textvariable=self.profile_mode,
            state="readonly",
            values=list(PLANS),
        ).pack(anchor="w", pady=6)

        ttk.Label(
            page,
            text=(
                "Apps to ask to close when this game starts "
                "(comma-separated .exe names)"
            ),
        ).pack(anchor="w", pady=(10, 4))

        ttk.Entry(
            page,
            textvariable=self.close_names,
        ).pack(fill="x")

        ttk.Label(
            page,
            text=(
                "Only visible application windows receive normal "
                "close requests. Applications may show save prompts. "
                "Closed apps stay closed."
            ),
            wraplength=980,
            style="Muted.TLabel",
        ).pack(anchor="w", pady=8)

        row = ttk.Frame(page)
        row.pack(fill="x", pady=6)

        self.button(
            row, "Save profile", self.save_profile
        )
        self.button(
            row, "Delete profile", self.delete_profile
        )
        self.button(
            row, "Stop / recover power", self.stop_profiles
        )

        ttk.Checkbutton(
            page,
            text=(
                "Enable automatic profiles while "
                "this app is running"
            ),
            variable=self.auto,
            command=self.auto_changed,
        ).pack(anchor="w", pady=12)

        ttk.Label(
            page,
            textvariable=self.game_status,
            wraplength=980,
            style="Accent.TLabel",
        ).pack(anchor="w", pady=8)

        ttk.Label(
            page,
            text=(
                "The first matching saved profile starts. Its power "
                "mode stays active until all processes with that "
                "game name exit. Then the previous power setting "
                "is restored. CPU sliders remain separately controlled."
            ),
            wraplength=980,
            style="Muted.TLabel",
        ).pack(anchor="w", pady=8)

    def load_profile(self, event=None):
        name = self.exe.get().strip().casefold()
        profile = self.profiles.get(name)

        if profile:
            self.profile_mode.set(profile["mode"])
            self.close_names.set(
                ", ".join(profile["close"])
            )

    def save_profile(self):
        name = self.exe.get().strip().casefold()

        close = [
            item.strip().casefold()
            for item in self.close_names.get().split(",")
            if item.strip()
        ]

        if any(
            not item.endswith(".exe")
            or "/" in item
            or "\\" in item
            for item in [name] + close
        ):
            messagebox.showerror(
                "Executable names",
                "Enter executable filenames ending in .exe.",
                parent=self.root,
            )
            return

        updated = dict(self.profiles)
        updated[name] = {
            "mode": self.profile_mode.get(),
            "close": sorted(set(close) - {name}),
        }

        try:
            save_game_json(PROFILE_FILE, updated)
            self.profiles = updated

            self.profile_picker.configure(
                values=list(updated)
            )
            self.log(
                "Profile saved. Changes take effect "
                "on the next game session."
            )

        except Exception as error:
            messagebox.showerror(
                "Save profile",
                str(error),
                parent=self.root,
            )

    def delete_profile(self):
        name = self.exe.get().strip().casefold()

        if name not in self.profiles:
            return

        updated = dict(self.profiles)
        del updated[name]

        try:
            save_game_json(PROFILE_FILE, updated)
            self.profiles = updated

            self.profile_picker.configure(
                values=list(updated)
            )
            self.log("Profile removed.")

        except Exception as error:
            messagebox.showerror(
                "Delete profile",
                str(error),
                parent=self.root,
            )

    # ---------- Automatic profile lifecycle ----------

    def auto_changed(self):
        if self.recovery_pending:
            self.auto.set(False)
            self.game_status.set(
                "Restore the unfinished session "
                "before enabling profiles."
            )

        elif not self.auto.get():
            self.stop_profiles()

    def stop_profiles(self):
        self.auto.set(False)

        if self.busy:
            self.log(
                "Stopping after the current operation finishes."
            )
            return

        if self.session:
            self.end_session()
        else:
            self.game_status.set(
                "Automatic profiles are off."
            )

    def end_session(self):
        session = dict(self.session)

        def work():
            try:
                return restore_game_session(session), None
            except Exception as error:
                return None, str(error)

        def done(result):
            state, error = result

            if error:
                self.auto.set(False)
                self.recovery_pending = True
                self.quitting = False

                self.game_status.set(
                    "Restore failed. Click Stop / recover "
                    "power to retry."
                )
                self.log(error)
                self.show_window()
                return

            self.session = None
            self.recovery_pending = False

            self.show_state(state)
            self.game_status.set(
                "Previous power setting restored."
            )

            if self.quitting:
                self.finish_quit()

        self.run(work, done)

    def watch_games(self):
        try:
            if not self.busy and not self.recovery_pending:
                if self.session and not self.auto.get():
                    self.end_session()

                elif self.auto.get():
                    names = set()

                    for process in psutil.process_iter(["name"]):
                        name = process.info.get("name")
                        if name:
                            names.add(name.casefold())

                    if self.session:
                        if self.session["game"] not in names:
                            self.end_session()

                    else:
                        match = next(
                            (
                                name
                                for name in self.profiles
                                if name in names
                            ),
                            None,
                        )

                        if match:
                            profile = dict(
                                self.profiles[match]
                            )
                            game_names = set(self.profiles)

                            def done(result):
                                session, state, message = result
                                self.session = session

                                self.log(message)
                                self.game_status.set(message)

                                if state is None:
                                    self.auto.set(False)
                                    self.recovery_pending = (
                                        self.session is not None
                                    )
                                else:
                                    self.show_state(state)

                            def begin():
                                try:
                                    return start_game_session(
                                        match,
                                        profile,
                                        game_names,
                                    )
                                except Exception as error:
                                    return (
                                        None,
                                        None,
                                        f"Could not start profile: {error}",
                                    )

                            self.run(begin, done)

        except Exception as error:
            self.auto.set(False)
            self.log(
                f"Automatic profiles paused: {error}"
            )

        self.root.after(1500, self.watch_games)

    def manual_allowed(self):
        if self.auto.get() or self.session:
            messagebox.showinfo(
                "Automatic profile active",
                (
                    "Use Stop / recover power before "
                    "changing power or CPU settings."
                ),
                parent=self.root,
            )
            return False

        return True

    def apply(self):
        if self.manual_allowed():
            super().apply()

    def restore(self):
        if self.manual_allowed():
            super().restore()

    def apply_cpu(self):
        if self.manual_allowed():
            super().apply_cpu()

    # ---------- Performance recording ----------

    def build_measurements(self, page):
        ttk.Label(
            page,
            text="Performance recording",
            style="Heading.TLabel",
        ).pack(anchor="w")

        ttk.Label(
            page,
            text=(
                "Records system CPU, RAM, disk throughput and "
                "network throughput once per second. Keeps the "
                "latest 3,600 samples in memory. Export a CSV "
                "before closing."
            ),
            wraplength=980,
            style="Muted.TLabel",
        ).pack(anchor="w", pady=12)

        row = ttk.Frame(page)
        row.pack(fill="x")

        self.button(
            row,
            "Start / stop recording",
            self.toggle_recording,
        )
        self.button(
            row, "Export CSV", self.export_measurements
        )
        self.button(
            row, "Clear recording", self.clear_measurements
        )
        self.button(
            row, "Minimize to tray", self.hide_window
        )

        ttk.Label(
            page,
            textvariable=self.measure_status,
            wraplength=980,
        ).pack(anchor="w", pady=20)

    def toggle_recording(self):
        self.recording = not self.recording

        if self.recording:
            self.measure_status.set("Recording…")
        else:
            self.measure_status.set(
                f"Stopped. {len(self.measurements)} "
                "samples retained."
            )

    def clear_measurements(self):
        self.recording = False
        self.measurements.clear()
        self.measure_status.set("Recording cleared.")

    def measure_tick(self):
        try:
            now = time.monotonic()
            cpu = psutil.cpu_times()
            total = sum(cpu)
            idle = cpu.idle + getattr(cpu, "iowait", 0)

            disk = psutil.disk_io_counters()
            network = psutil.net_io_counters()

            counters = (
                disk.read_bytes if disk else 0,
                disk.write_bytes if disk else 0,
                network.bytes_recv if network else 0,
                network.bytes_sent if network else 0,
            )

            if self.previous_sample and self.recording:
                (
                    old_time,
                    old_total,
                    old_idle,
                    old_counters,
                ) = self.previous_sample

                seconds = max(now - old_time, 0.001)
                delta = total - old_total

                if delta > 0:
                    usage = 100 * (
                        1 - (idle - old_idle) / delta
                    )
                else:
                    usage = 0

                memory = psutil.virtual_memory()

                rates = [
                    max(0, new - old) / seconds / 1048576
                    for new, old in zip(counters, old_counters)
                ]

                row = {
                    "time": datetime.now().astimezone().isoformat(
                        timespec="seconds"
                    ),
                    "game": (
                        self.session["game"]
                        if self.session
                        else ""
                    ),
                    "cpu_percent": round(
                        max(0, min(100, usage)), 2
                    ),
                    "ram_percent": memory.percent,
                    "available_ram_gb": round(
                        memory.available / 1073741824, 3
                    ),
                    "disk_read_mb_s": round(rates[0], 3),
                    "disk_write_mb_s": round(rates[1], 3),
                    "network_receive_mb_s": round(rates[2], 3),
                    "network_send_mb_s": round(rates[3], 3),
                }

                self.measurements.append(row)

                average = sum(
                    item["cpu_percent"]
                    for item in self.measurements
                ) / len(self.measurements)

                self.measure_status.set(
                    f"Recording · {len(self.measurements)} samples\n"
                    f"CPU {row['cpu_percent']:.1f}% · "
                    f"average {average:.1f}% · "
                    f"RAM {memory.percent:.1f}%\n"
                    f"Disk read/write "
                    f"{rates[0]:.1f}/{rates[1]:.1f} MB/s\n"
                    f"Network receive/send "
                    f"{rates[2]:.1f}/{rates[3]:.1f} MB/s"
                )

            self.previous_sample = (
                now, total, idle, counters
            )

        except (OSError, psutil.Error) as error:
            self.measure_status.set(str(error))

        self.root.after(1000, self.measure_tick)

    def export_measurements(self):
        if not self.measurements:
            messagebox.showinfo(
                "Export",
                "Record some samples first.",
                parent=self.root,
            )
            return

        filename = filedialog.asksaveasfilename(
            parent=self.root,
            defaultextension=".csv",
            initialfile="performance.csv",
            filetypes=[("CSV files", "*.csv")],
        )

        if filename:
            try:
                with open(
                    filename,
                    "w",
                    newline="",
                    encoding="utf-8-sig",
                ) as stream:
                    writer = csv.DictWriter(
                        stream,
                        fieldnames=list(self.measurements[0]),
                    )
                    writer.writeheader()
                    writer.writerows(
                        list(self.measurements)
                    )

                self.log(
                    f"Exported measurements to {filename}"
                )

            except OSError as error:
                messagebox.showerror(
                    "CSV export",
                    str(error),
                    parent=self.root,
                )

    # ---------- System tray ----------

    def setup_tray(self):
        try:
            import pystray
            from PIL import Image, ImageDraw

            icon = Image.new(
                "RGB", (64, 64), "#101722"
            )
            draw = ImageDraw.Draw(icon)
            draw.ellipse(
                (12, 12, 52, 52),
                fill="#69dfbd",
            )

            self.tray = pystray.Icon(
                "WindowsOptimizer",
                icon,
                "Windows Optimizer",
                menu=pystray.Menu(
                    pystray.MenuItem(
                        "Show",
                        lambda: self.tray_events.put("show"),
                        default=True,
                    ),
                    pystray.MenuItem(
                        "Stop profiles and restore",
                        lambda: self.tray_events.put("stop"),
                    ),
                    pystray.MenuItem(
                        "Quit",
                        lambda: self.tray_events.put("quit"),
                    ),
                ),
            )

            self.tray.run_detached()

        except Exception as error:
            self.tray = None
            self.log(f"Tray unavailable: {error}")

    def tray_tick(self):
        try:
            event = self.tray_events.get_nowait()
        except queue.Empty:
            event = None

        if event == "show":
            self.show_window()

        elif event == "stop":
            self.stop_profiles()

        elif event == "quit":
            self.show_window()
            self.close()

        if not self.closed:
            self.root.after(250, self.tray_tick)

    def show_window(self):
        self.root.deiconify()
        self.root.lift()

    def hide_window(self):
        if self.tray:
            self.root.withdraw()
        else:
            self.root.iconify()

    def close(self):
        if self.busy:
            self.show_window()
            messagebox.showinfo(
                "Working",
                "Wait for the current operation, then quit.",
                parent=self.root,
            )
            return

        if self.measurements:
            approved = messagebox.askyesno(
                "Quit?",
                (
                    "Recorded samples are stored in memory. "
                    "Quit without another CSV export?"
                ),
                parent=self.root,
            )

            if not approved:
                return

        self.auto.set(False)
        self.quitting = True

        if self.session:
            self.end_session()
        else:
            self.finish_quit()

    def finish_quit(self):
        self.closed = True

        if self.tray:
            self.tray.stop()

        self.root.destroy()
'''


def main():
    folder = Path(__file__).resolve().parent

    source = folder / "optimizer_updated.py"
    if not source.exists():
        source = folder / "optimizer.py"

    target = folder / "optimizer_gaming.py"

    if target.exists():
        raise SystemExit(
            "optimizer_gaming.py already exists. "
            "Rename it before generating again."
        )

    if not source.exists():
        raise SystemExit(
            "Place this script beside your complete "
            "optimizer.py or optimizer_updated.py."
        )

    text = source.read_text(encoding="utf-8-sig")
    tree = ast.parse(text)

    classes = {
        node.name
        for node in tree.body
        if isinstance(node, ast.ClassDef)
    }

    functions = {
        node.name
        for node in tree.body
        if isinstance(node, ast.FunctionDef)
    }

    required = {
        "snapshot",
        "apply_mode",
        "restore_state",
        "list_apps",
        "close_app",
    }

    if not required <= functions:
        raise SystemExit(
            "Use the complete standalone optimizer source "
            "in this folder."
        )

    base = next(
        (
            name
            for name in (
                "MaintenanceOptimizer",
                "OptimizerPro",
                "Optimizer",
            )
            if name in classes
        ),
        None,
    )

    if not base or "GameOptimizer" in classes:
        raise SystemExit(
            "Source is missing the original app "
            "or already has this upgrade."
        )

    lines = text.splitlines(keepends=True)

    position = next(
        (
            node.lineno - 1
            for node in tree.body
            if isinstance(node, ast.If)
            and ast.unparse(node.test)
            == "__name__ == '__main__'"
        ),
        None,
    )

    if position is None:
        raise SystemExit(
            "Could not locate the startup block."
        )

    startup, count = re.subn(
        r"(?m)^(\s*)(?:MaintenanceOptimizer|OptimizerPro|Optimizer)\(root\)",
        r"\1GameOptimizer(root)",
        "".join(lines[position:]),
    )

    if count != 1:
        raise SystemExit(
            "Could not locate the app's startup call."
        )

    result = (
        "".join(lines[:position])
        + ADDITION.replace("BASE_CLASS", base)
        + "\n"
        + startup
    )

    compile(result, str(target), "exec")

    with target.open("x", encoding="utf-8") as stream:
        stream.write(result)

    print(
        "Created optimizer_gaming.py.\n"
        "Run: py optimizer_gaming.py"
    )


if __name__ == "__main__":
    main()