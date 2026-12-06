from pathlib import Path
import ast
import re


ADDITION = r'''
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


class MaintenanceOptimizer(BASE_CLASS):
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
'''


def main():
    source = Path(__file__).with_name("optimizer.py")
    target = source.with_name("optimizer_updated.py")

    if not source.exists():
        raise SystemExit(
            "Place this updater beside your existing optimizer.py."
        )

    text = source.read_text(encoding="utf-8-sig")
    tree = ast.parse(text)

    classes = {
        node.name
        for node in tree.body
        if isinstance(node, ast.ClassDef)
    }

    if "MaintenanceOptimizer" in classes:
        raise SystemExit(
            "This source already contains the maintenance upgrade."
        )

    base = (
        "OptimizerPro"
        if "OptimizerPro" in classes
        else "Optimizer"
    )

    if base not in classes:
        raise SystemExit(
            "The complete standalone optimizer.py is required."
        )

    lines = text.splitlines(keepends=True)
    position = None

    for node in tree.body:
        if (
            isinstance(node, ast.If)
            and ast.unparse(node.test)
            == "__name__ == '__main__'"
        ):
            position = node.lineno - 1
            break

    if position is None:
        raise SystemExit(
            "Could not locate the application's startup block."
        )

    startup = "".join(lines[position:])

    startup, count = re.subn(
        r"(?m)^(\s*)(?:Optimizer|OptimizerPro)\(root\)",
        r"\1MaintenanceOptimizer(root)",
        startup,
    )

    if count != 1:
        raise SystemExit(
            "Could not identify the application startup call."
        )

    updated = (
        "".join(lines[:position])
        + ADDITION.replace("BASE_CLASS", base)
        + "\n"
        + startup
    )

    compile(updated, str(target), "exec")

    if target.exists():
        raise SystemExit(
            "optimizer_updated.py already exists. Rename it "
            "before running this updater again."
        )

    with target.open("x", encoding="utf-8") as stream:
        stream.write(updated)

    print(
        "Created optimizer_updated.py.\n"
        "Run it with: py optimizer_updated.py"
    )


if __name__ == "__main__":
    main()