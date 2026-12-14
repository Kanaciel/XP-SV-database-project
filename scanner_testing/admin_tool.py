"""Admin tool (window): rename stored data and manage scan targets.

    python admin_tool.py                 uses the database from scanner_settings.env
    python admin_tool.py --db other.db   opens another database file

Tab "Rename data": change a value in every stored report at once, e.g.
test_station "Chroma 1" -> "Chroma 45kV", without rescanning. Preview first;
a backup copy of the database is made before anything is written.

Tab "Scan targets": the same jobs as manage_targets.py (add, edit, enable,
disable, delete, set password, check login), with buttons instead of commands.

Safe to use while the scanner and the web app are running.
"""
import argparse
import contextlib
import logging
import os
import queue
import sqlite3
import subprocess
import sys
import threading
import tkinter as tk
from contextlib import closing
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

import data_edit
import settings
from config import NetworkTarget
from credentials import CredentialError
from database import DatabaseManager
from parsers import ReportParserFactory

PARSER_CHOICES = ("auto", *ReportParserFactory.parser_names())
EMPTY_LABEL = "(empty)"


def open_folder(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    if sys.platform == "win32":
        os.startfile(str(path))  # noqa: S606 - opens Explorer
    else:
        subprocess.Popen(["xdg-open", str(path)])


class Busy:
    """Run slow work off the window's thread, then call on_done(result) or
    on_error(exc) back on it, so the window never freezes."""

    def __init__(self, root: tk.Tk):
        self.root = root

    def run(self, work, on_done, on_error=None):
        box = {}

        def target():
            try:
                box["result"] = work()
            except BaseException as e:  # noqa: BLE001 - shown to the user
                box["error"] = e

        thread = threading.Thread(target=target, daemon=True)
        self.root.config(cursor="watch")
        thread.start()

        def poll():
            if thread.is_alive():
                self.root.after(100, poll)
                return
            self.root.config(cursor="")
            if "error" in box:
                (on_error or self.show_error)(box["error"])
            else:
                on_done(box.get("result"))

        self.root.after(100, poll)

    def show_error(self, e):
        messagebox.showerror("Error", str(e) or e.__class__.__name__, parent=self.root)


class App(tk.Tk):
    def __init__(self, db_path: Path):
        super().__init__()
        self.title("XP-SV admin tool")
        self.geometry("1100x680")
        self.minsize(900, 560)
        self.busy = Busy(self)
        self.db_path = None
        self.db = None

        top = ttk.Frame(self, padding=(10, 8))
        top.pack(fill="x")
        ttk.Label(top, text="Database:").pack(side="left")
        self.db_label = ttk.Label(top, text="", font=("Segoe UI", 9, "bold"))
        self.db_label.pack(side="left", padx=6)
        ttk.Button(top, text="Open another database...", command=self.choose_db).pack(side="right")
        ttk.Button(top, text="Open backups folder", command=self.open_backups).pack(side="right", padx=6)

        notebook = ttk.Notebook(self)
        notebook.pack(fill="both", expand=True, padx=10, pady=(0, 10))
        self.rename_tab = RenameTab(notebook, self)
        self.targets_tab = TargetsTab(notebook, self)
        notebook.add(self.rename_tab, text="  Rename data  ")
        notebook.add(self.targets_tab, text="  Scan targets  ")

        if not self.open_db(db_path):
            self.after(0, self.first_open_failed)

    def first_open_failed(self):
        name = filedialog.askopenfilename(
            parent=self, title="Open report database", initialdir=str(Path(settings.DB_PATH).parent),
            filetypes=[("SQLite database", "*.db"), ("All files", "*.*")])
        if not name or not self.open_db(Path(name)):
            self.destroy()

    # ---- database -----------------------------------------------------
    @property
    def backup_dir(self) -> Path:
        return self.db_path.parent / "backups"

    @property
    def log_path(self) -> Path:
        return Path(settings.LOG_DIR) / "admin_changes.log"

    def open_db(self, path: Path) -> bool:
        path = Path(path).resolve()
        if not path.is_file():
            messagebox.showerror("Database not found", f"{path}\n\ndoes not exist. Start the scanner "
                                 "once to create it, or open another file.", parent=self)
            return False
        try:
            with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=10)) as con:
                tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        except sqlite3.Error as e:
            messagebox.showerror("Cannot open database", f"{path}\n\n{e}", parent=self)
            return False
        if "test_reports" not in tables:
            messagebox.showerror("Not a report database",
                                 f"{path}\n\nhas no test_reports table.", parent=self)
            return False
        self.db_path = path
        # Same class the scanner and manage_targets.py use (also adds any
        # new columns from schema.py, exactly like the scanner would).
        self.db = DatabaseManager(path, busy_timeout=settings.DB_BUSY_TIMEOUT_SECONDS)
        self.db_label.config(text=str(path))
        self.rename_tab.reload()
        self.targets_tab.reload()
        return True

    def choose_db(self):
        name = filedialog.askopenfilename(
            parent=self, title="Open report database",
            initialdir=str(self.db_path.parent if self.db_path else Path(settings.DB_PATH).parent),
            filetypes=[("SQLite database", "*.db"), ("All files", "*.*")])
        if name:
            self.open_db(Path(name))

    def open_backups(self):
        if self.db_path:
            open_folder(self.backup_dir)


# ======================================================================
# Tab 1: rename data
# ======================================================================
class RenameTab(ttk.Frame):
    def __init__(self, parent, app: App):
        super().__init__(parent, padding=10)
        self.app = app
        self.previewed = None  # the plan shown in the preview; Apply needs it

        self.columnconfigure(0, weight=1, uniform="half")
        self.columnconfigure(1, weight=1, uniform="half")
        self.rowconfigure(0, weight=1)

        # ---- left: pick a column and a current value ----
        left = ttk.LabelFrame(self, text=" 1. Pick what to rename ", padding=8)
        left.grid(row=0, column=0, sticky="nsew", padx=(0, 6))
        left.columnconfigure(1, weight=1)
        left.rowconfigure(2, weight=1)

        ttk.Label(left, text="Column:").grid(row=0, column=0, sticky="w")
        self.column = tk.StringVar(value="test_station")
        self.column_box = ttk.Combobox(left, textvariable=self.column, state="readonly")
        self.column_box.grid(row=0, column=1, sticky="ew", pady=2)
        self.column_box.bind("<<ComboboxSelected>>", lambda e: self.on_column_change())

        ttk.Label(left, text="Search:").grid(row=1, column=0, sticky="w")
        self.search = tk.StringVar()
        search_entry = ttk.Entry(left, textvariable=self.search)
        search_entry.grid(row=1, column=1, sticky="ew", pady=2)
        search_entry.bind("<Return>", lambda e: self.load_values())
        self.search.trace_add("write", lambda *a: self.after_idle(self.load_values))

        frame = ttk.Frame(left)
        frame.grid(row=2, column=0, columnspan=2, sticky="nsew", pady=(6, 0))
        frame.columnconfigure(0, weight=1)
        frame.rowconfigure(0, weight=1)
        self.values = ttk.Treeview(frame, columns=("value", "rows"), show="headings", selectmode="browse")
        self.values.heading("value", text="Current value")
        self.values.heading("rows", text="Reports")
        self.values.column("value", width=260)
        self.values.column("rows", width=80, anchor="e", stretch=False)
        self.values.grid(row=0, column=0, sticky="nsew")
        sb = ttk.Scrollbar(frame, orient="vertical", command=self.values.yview)
        sb.grid(row=0, column=1, sticky="ns")
        self.values.configure(yscrollcommand=sb.set)
        self.values.bind("<<TreeviewSelect>>", lambda e: self.on_value_pick())
        self.values_note = ttk.Label(left, text="", foreground="#666")
        self.values_note.grid(row=3, column=0, columnspan=2, sticky="w", pady=(4, 0))
        self._value_by_iid = {}

        # ---- right: the change, preview and apply ----
        right = ttk.LabelFrame(self, text=" 2. Describe the change ", padding=8)
        right.grid(row=0, column=1, sticky="nsew", padx=(6, 0))
        right.columnconfigure(1, weight=1)
        right.rowconfigure(8, weight=1)

        self.mode = tk.StringVar(value=data_edit.MODE_EXACT)
        ttk.Radiobutton(right, text="Whole value equals the old value", variable=self.mode,
                        value=data_edit.MODE_EXACT, command=self.on_change).grid(
            row=0, column=0, columnspan=2, sticky="w")
        ttk.Radiobutton(right, text="Replace a piece of text inside values (e.g. \"-VN\" -> \"-VNA\")",
                        variable=self.mode, value=data_edit.MODE_CONTAINS,
                        command=self.on_change).grid(row=1, column=0, columnspan=2, sticky="w")

        ttk.Label(right, text="Old value:").grid(row=2, column=0, sticky="w", pady=(8, 2))
        self.old = tk.StringVar()
        self.old_entry = ttk.Entry(right, textvariable=self.old)
        self.old_entry.grid(row=2, column=1, sticky="ew", pady=(8, 2))

        opts = ttk.Frame(right)
        opts.grid(row=3, column=1, sticky="w")
        self.old_empty = tk.BooleanVar(value=False)
        self.old_empty_cb = ttk.Checkbutton(opts, text="Old value is empty (blank cells)",
                                            variable=self.old_empty, command=self.on_change)
        self.old_empty_cb.pack(side="left")
        self.ignore_case = tk.BooleanVar(value=False)
        self.ignore_case_cb = ttk.Checkbutton(opts, text="Ignore case and extra spaces",
                                              variable=self.ignore_case, command=self.on_change)
        self.ignore_case_cb.pack(side="left", padx=(12, 0))

        ttk.Label(right, text="New value:").grid(row=4, column=0, sticky="w", pady=2)
        self.new = tk.StringVar()
        ttk.Entry(right, textvariable=self.new).grid(row=4, column=1, sticky="ew", pady=2)

        self.rename_targets = tk.BooleanVar(value=True)
        self.rename_targets_cb = ttk.Checkbutton(
            right, variable=self.rename_targets, command=self.on_change,
            text="Also rename it in Scan targets (so new reports get the new name)")
        self.rename_targets_cb.grid(row=5, column=0, columnspan=2, sticky="w", pady=(6, 0))

        buttons = ttk.Frame(right)
        buttons.grid(row=6, column=0, columnspan=2, sticky="w", pady=8)
        ttk.Button(buttons, text="Preview", command=self.do_preview).pack(side="left")
        self.apply_btn = ttk.Button(buttons, text="Apply change...", command=self.do_apply, state="disabled")
        self.apply_btn.pack(side="left", padx=8)

        ttk.Label(right, text="Preview:").grid(row=7, column=0, columnspan=2, sticky="w")
        self.out = tk.Text(right, height=12, wrap="none", font=("Consolas", 9), state="disabled")
        self.out.grid(row=8, column=0, columnspan=2, sticky="nsew")

        for var in (self.old, self.new):
            var.trace_add("write", lambda *a: self.on_change())

    # ---- helpers ----
    def say(self, text):
        self.out.config(state="normal")
        self.out.delete("1.0", "end")
        self.out.insert("1.0", text)
        self.out.config(state="disabled")

    def plan(self) -> data_edit.RenamePlan:
        mode = self.mode.get()
        empty = self.old_empty.get() and mode == data_edit.MODE_EXACT
        return data_edit.RenamePlan(
            column=self.column.get(), old=None if empty else self.old.get(),
            new=self.new.get(), mode=mode,
            ignore_case=self.ignore_case.get() and mode == data_edit.MODE_EXACT)

    def on_change(self):
        exact = self.mode.get() == data_edit.MODE_EXACT
        self.old_empty_cb.config(state="normal" if exact else "disabled")
        self.ignore_case_cb.config(state="normal" if exact else "disabled")
        self.old_entry.config(state="disabled" if (exact and self.old_empty.get()) else "normal")
        is_station = self.column.get() == "test_station"
        self.rename_targets_cb.config(state="normal" if is_station else "disabled")
        # anything changed since the preview: preview again before applying
        if self.previewed is not None:
            self.previewed = None
            self.apply_btn.config(state="disabled")
            self.say("Changed since the preview. Press Preview again.")

    def on_column_change(self):
        self.search.set("")
        self.load_values()
        self.on_change()

    def reload(self):
        cols = data_edit.editable_columns(self.app.db_path)
        self.column_box.config(values=cols)
        if self.column.get() not in cols:
            self.column.set(cols[0] if cols else "")
        self.load_values()
        self.on_change()
        self.say("Pick a value on the left (or type one), type the new value, then press Preview.")

    def load_values(self):
        column = self.column.get()
        if not column or self.app.db_path is None:
            return
        try:
            rows = data_edit.distinct_values(self.app.db_path, column, self.search.get().strip(), 1001)
        except (sqlite3.Error, data_edit.EditError) as e:
            self.values_note.config(text=f"Cannot read values: {e}")
            return
        self.values.delete(*self.values.get_children())
        self._value_by_iid = {}
        for value, n in rows[:1000]:
            iid = self.values.insert("", "end", values=(EMPTY_LABEL if value in (None, "") else value, n))
            self._value_by_iid[iid] = value
        more = " (first 1000 shown, use Search)" if len(rows) > 1000 else ""
        self.values_note.config(text=f"{min(len(rows), 1000)} different values{more}. Click one to use it.")

    def on_value_pick(self):
        sel = self.values.selection()
        if not sel:
            return
        value = self._value_by_iid.get(sel[0])
        self.mode.set(data_edit.MODE_EXACT)
        if value in (None, ""):
            self.old_empty.set(True)
            self.old.set("")
        else:
            self.old_empty.set(False)
            self.old.set(value)
        self.on_change()

    # ---- actions ----
    def do_preview(self):
        plan = self.plan()
        db_path = self.app.db_path

        def done(p: data_edit.Preview):
            lines = [f"Change:  {plan.describe()}", ""]
            if p.rows == 0:
                lines.append("No reports match. Nothing would change.")
            else:
                lines.append(f"{p.rows:,} report(s) will change.")
                if p.rows_already_new:
                    lines.append(f"{p.rows_already_new:,} report(s) already have the new value; "
                                 "afterwards they all share it (merged).")
                lines += ["", "Examples (report id: before -> after):"]
                lines += [f"  {rid}: {before!r} -> {after!r}" for rid, before, after in p.samples]
                if p.rows > len(p.samples):
                    lines.append(f"  ... and {p.rows - len(p.samples):,} more")
            if plan.column == "test_station":
                lines.append("")
                if not p.targets:
                    lines.append("No scan target uses this station name.")
                elif self.rename_targets.get():
                    lines.append("Scan targets that will also be renamed:")
                    lines += [f"  {path}: {b!r} -> {a!r}" for path, b, a in p.targets]
                else:
                    lines.append("WARNING: these scan targets keep the OLD name, so new reports "
                                 "will still be saved as the old name:")
                    lines += [f"  {path}: {b!r}" for path, b, _ in p.targets]
            lines += ["", f"A backup of the database is made first, in {self.app.backup_dir}"]
            self.say("\n".join(lines))
            has_work = p.rows > 0 or (self.rename_targets.get() and p.targets)
            self.previewed = (plan, p) if has_work else None
            self.apply_btn.config(state="normal" if has_work else "disabled")

        def failed(e):
            self.previewed = None
            self.apply_btn.config(state="disabled")
            self.say(f"Cannot preview: {e}")

        self.busy.run(lambda: data_edit.preview(db_path, plan), done, failed)

    @property
    def busy(self):
        return self.app.busy

    def do_apply(self):
        if self.previewed is None:
            return
        plan, p = self.previewed
        rename_targets = self.rename_targets.get() and plan.column == "test_station"
        extra = f"\nand {len(p.targets)} scan target(s)" if rename_targets and p.targets else ""
        if not messagebox.askyesno(
                "Apply change?",
                f"{plan.describe()}\n\nThis changes {p.rows:,} report(s){extra}.\n\n"
                "A backup copy of the database is made first. Continue?", parent=self):
            return
        db_path, log_path = self.app.db_path, self.app.log_path

        def done(r: data_edit.Result):
            self.previewed = None
            self.apply_btn.config(state="disabled")
            msg = (f"Done. {r.rows:,} report(s) changed"
                   + (f", {r.targets} scan target(s) renamed" if r.targets else "") + ".\n\n"
                   f"Backup of the database before the change:\n{r.backup_path}\n\n"
                   "If the scanner was in the middle of scanning this station, a few new "
                   "reports may still get the old name. Preview the same change again "
                   "after the scan to catch them.")
            self.say(msg)
            self.load_values()
            self.app.targets_tab.reload()
            messagebox.showinfo("Done", msg, parent=self)

        self.say("Making a backup and applying the change...")
        self.busy.run(lambda: data_edit.apply(db_path, plan, rename_targets=rename_targets,
                                              backup_dir=self.app.backup_dir, log_path=log_path),
                      done)


# ======================================================================
# Tab 2: scan targets (what manage_targets.py does)
# ======================================================================
class TargetsTab(ttk.Frame):
    COLS = (("status", "Status", 100), ("path", "Folder (share path)", 260),
            ("station", "Station name", 140), ("parser", "Parser", 80),
            ("user", "Username", 150), ("pw", "Password", 80))

    def __init__(self, parent, app: App):
        super().__init__(parent, padding=10)
        self.app = app
        self.columnconfigure(0, weight=1)
        self.rowconfigure(0, weight=3)
        self.rowconfigure(3, weight=2)

        frame = ttk.Frame(self)
        frame.grid(row=0, column=0, sticky="nsew")
        frame.columnconfigure(0, weight=1)
        frame.rowconfigure(0, weight=1)
        self.tree = ttk.Treeview(frame, columns=[c[0] for c in self.COLS], show="headings",
                                 selectmode="browse")
        for key, title, width in self.COLS:
            self.tree.heading(key, text=title)
            self.tree.column(key, width=width, stretch=key in ("path", "station", "user"))
        self.tree.grid(row=0, column=0, sticky="nsew")
        self.tree.bind("<Double-1>", lambda e: self.edit())
        self.tree.tag_configure("off", foreground="#999")

        bar = ttk.Frame(self)
        bar.grid(row=1, column=0, sticky="w", pady=8)
        for text, cmd in (("Add...", self.add), ("Edit...", self.edit),
                          ("Enable / Disable", self.toggle), ("Set password...", self.set_password),
                          ("Delete...", self.delete), ("Check login", self.check_one),
                          ("Check all", self.check_all), ("Refresh", self.reload)):
            ttk.Button(bar, text=text, command=cmd).pack(side="left", padx=(0, 6))

        ttk.Label(self, text="Output:").grid(row=2, column=0, sticky="w")
        self.out = tk.Text(self, height=8, wrap="word", font=("Consolas", 9), state="disabled")
        self.out.grid(row=3, column=0, sticky="nsew")
        self.say("Changes here take effect at the scanner's next cycle; no restart needed.\n"
                 "Passwords are stored encrypted for this Windows account, like manage_targets.py.")

    @property
    def db(self) -> DatabaseManager:
        return self.app.db

    def say(self, text, append=False):
        self.out.config(state="normal")
        if not append:
            self.out.delete("1.0", "end")
        self.out.insert("end", text)
        self.out.see("end")
        self.out.config(state="disabled")

    def reload(self):
        if self.db is None:
            return
        selected = self.selected_path()
        self.tree.delete(*self.tree.get_children())
        with_pw = self.db.paths_with_password()
        for t in self.db.get_targets(with_passwords=False):
            self.tree.insert("", "end", iid=t.path, tags=() if t.enabled else ("off",), values=(
                "ON" if t.enabled else "OFF (paused)", t.path,
                t.test_station or "(from IP)", t.parser_type, t.username or "",
                "set" if t.path in with_pw else "none"))
        if selected and self.tree.exists(selected):
            self.tree.selection_set(selected)

    def selected_path(self):
        sel = self.tree.selection()
        return sel[0] if sel else None

    def need_selection(self):
        path = self.selected_path()
        if path is None:
            messagebox.showinfo("Pick a target", "Click a target in the list first.", parent=self)
        return path

    # ---- add / edit ----
    def add(self):
        TargetDialog(self, None)

    def edit(self):
        path = self.need_selection()
        if path:
            TargetDialog(self, self.db.get_target(path))

    def save(self, old: NetworkTarget, new: NetworkTarget, password, clear_password) -> bool:
        """Called by the dialog. True = saved, close the dialog."""
        db = self.db
        try:
            if old is None and db.get_target(new.path):
                raise data_edit.EditError(f"There is already a target with path {new.path}. "
                                          "Edit that one instead.")
            if old is not None and new.path != old.path:
                data_edit.rename_target_path(self.app.db_path, old.path, new.path)
            if password:
                new.password = password
                db.upsert_target(new)                      # encrypts it
            elif clear_password:
                db.upsert_target(new)                      # password None -> removed
            else:
                db.upsert_target(new, keep_password=True)  # same as the CLI's add
        except (data_edit.EditError, CredentialError, sqlite3.Error) as e:
            messagebox.showerror("Not saved", str(e), parent=self)
            return False
        action = "Added" if old is None else "Saved"
        data_edit.write_log(self.app.log_path, f"TARGET {action.lower()} {new.path} station={new.test_station!r} "
                                               f"user={new.username!r} parser={new.parser_type}"
                                               + (" password=changed" if password else "")
                                               + (" password=cleared" if clear_password else "")
                                               + (f" (was {old.path})" if old and old.path != new.path else ""))
        self.reload()
        self.tree.selection_set(new.path)
        self.say(f"{action} {new.path}.")
        if old is not None and old.test_station and new.test_station \
                and old.test_station != new.test_station:
            self.after(50, lambda: self.offer_report_rename(old.test_station, new.test_station))
        return True

    def offer_report_rename(self, old_name, new_name):
        """Station renamed here: offer the same rename for reports already stored."""
        plan = data_edit.RenamePlan("test_station", old_name, new_name)
        try:
            n = data_edit.preview(self.app.db_path, plan, sample_size=0).rows
        except (data_edit.EditError, sqlite3.Error):
            return
        if n == 0 or not messagebox.askyesno(
                "Rename stored reports too?",
                f"{n:,} stored report(s) still have station {old_name!r}.\n\n"
                f"Rename them to {new_name!r} as well? (A backup is made first.)", parent=self):
            return
        self.say(f"\nRenaming {n:,} stored report(s)...", append=True)
        self.app.busy.run(
            lambda: data_edit.apply(self.app.db_path, plan, rename_targets=False,
                                    backup_dir=self.app.backup_dir, log_path=self.app.log_path),
            lambda r: (self.say(f"\nRenamed {r.rows:,} report(s). Backup: {r.backup_path}", append=True),
                       self.app.rename_tab.load_values()))

    # ---- other actions ----
    def toggle(self):
        path = self.need_selection()
        if not path:
            return
        t = self.db.get_target(path)
        self.db.set_target_enabled(path, not t.enabled)
        data_edit.write_log(self.app.log_path, f"TARGET {'disabled' if t.enabled else 'enabled'} {path}")
        self.reload()
        self.say(f"{'Paused' if t.enabled else 'Resumed'} scanning {path}.")

    def set_password(self):
        path = self.need_selection()
        if path:
            PasswordDialog(self, path)

    def store_password(self, path, password) -> bool:
        try:
            self.db.set_target_password(path, password or None)
        except CredentialError as e:
            messagebox.showerror("Not saved", str(e), parent=self)
            return False
        data_edit.write_log(self.app.log_path, f"TARGET password {'changed' if password else 'cleared'} {path}")
        self.reload()
        self.say("Password saved (encrypted)." if password else "Password cleared.")
        return True

    def delete(self):
        path = self.need_selection()
        if not path:
            return
        if not messagebox.askyesno(
                "Delete target?",
                f"Stop scanning and remove this target?\n\n{path}\n\n"
                "Reports already collected from it stay in the database. "
                "(To pause it instead, use Enable / Disable.)", parent=self, icon="warning"):
            return
        self.db.delete_target(path)
        data_edit.write_log(self.app.log_path, f"TARGET deleted {path}")
        self.reload()
        self.say(f"Deleted {path}.")

    def check_one(self):
        path = self.need_selection()
        if path:
            self.run_check(path)

    def check_all(self):
        self.run_check(None)

    def run_check(self, path):
        """Runs manage_targets.py's own 'check' and shows what it prints."""
        import manage_targets
        lines = queue.Queue()

        class Writer:
            def write(self, s):
                lines.put(s)

            def flush(self):
                pass

        handler = logging.StreamHandler(Writer())
        handler.setFormatter(logging.Formatter("  %(levelname)s: %(message)s\n"))
        handler.terminator = ""
        db = self.db

        def work():
            root = logging.getLogger()
            root.addHandler(handler)  # also makes the CLI's basicConfig a no-op
            old_level = root.level
            root.setLevel(logging.INFO)
            try:
                with contextlib.redirect_stdout(Writer()):
                    manage_targets.cmd_check(db, argparse.Namespace(path=path))
            except SystemExit as e:  # the CLI exits with a message for "no targets"
                if e.code not in (None, 0):
                    lines.put(f"{e.code}\n")
            finally:
                root.removeHandler(handler)
                root.setLevel(old_level)

        def pump():
            while not lines.empty():
                self.say(lines.get(), append=True)
            if running[0]:
                self.after(200, pump)

        running = [True]

        def finished(_=None):
            running[0] = False
            pump()
            self.say("\nCheck finished.\n", append=True)

        def failed(e):
            finished()
            self.say(f"Check failed: {e}\n", append=True)

        self.say("Checking (this can take a while for computers that are off)...\n")
        pump()
        self.app.busy.run(work, finished, failed)


class TargetDialog(tk.Toplevel):
    def __init__(self, tab: TargetsTab, target):
        super().__init__(tab)
        self.tab, self.target = tab, target
        self.title("Add scan target" if target is None else "Edit scan target")
        self.transient(tab.winfo_toplevel())
        self.resizable(False, False)
        f = ttk.Frame(self, padding=12)
        f.pack(fill="both", expand=True)
        f.columnconfigure(1, weight=1)

        t = target or NetworkTarget(path="")
        self.path = tk.StringVar(value=t.path)
        self.station = tk.StringVar(value=t.test_station or "")
        self.user = tk.StringVar(value=t.username or "")
        self.parser = tk.StringVar(value=t.parser_type or "auto")
        self.enabled = tk.BooleanVar(value=t.enabled)
        self.pw1, self.pw2 = tk.StringVar(), tk.StringVar()
        self.clear_pw = tk.BooleanVar(value=False)

        rows = (
            ("Folder (share path):", ttk.Entry(f, textvariable=self.path, width=48),
             r"e.g. \\172.24.125.10\Reports"),
            ("Station name:", ttk.Entry(f, textvariable=self.station),
             "Shown in the reports. Blank = use the computer's IP."),
            ("Username:", ttk.Entry(f, textvariable=self.user),
             r"e.g. 172.24.125.10\scanner. Blank = no login needed."),
            ("Parser:", ttk.Combobox(f, textvariable=self.parser, values=PARSER_CHOICES, state="readonly"),
             "auto = pick by file type (normal)"),
            ("Password:", ttk.Entry(f, textvariable=self.pw1, show="*"),
             "Leave blank to keep the stored password." if target else ""),
            ("Repeat password:", ttk.Entry(f, textvariable=self.pw2, show="*"), ""),
        )
        r = 0
        for label, widget, hint in rows:
            ttk.Label(f, text=label).grid(row=r, column=0, sticky="w", pady=(6, 0))
            widget.grid(row=r, column=1, sticky="ew", pady=(6, 0))
            r += 1
            if hint:
                ttk.Label(f, text=hint, foreground="#666").grid(row=r, column=1, sticky="w")
                r += 1
        ttk.Checkbutton(f, text="Scan this target (untick to pause)", variable=self.enabled).grid(
            row=r, column=1, sticky="w", pady=(8, 0))
        r += 1
        if target is not None:
            ttk.Checkbutton(f, text="Remove the stored password", variable=self.clear_pw).grid(
                row=r, column=1, sticky="w")
            r += 1
        b = ttk.Frame(f)
        b.grid(row=r, column=0, columnspan=2, sticky="e", pady=(12, 0))
        ttk.Button(b, text="Save", command=self.save).pack(side="left", padx=6)
        ttk.Button(b, text="Cancel", command=self.destroy).pack(side="left")
        self.bind("<Return>", lambda e: self.save())
        self.bind("<Escape>", lambda e: self.destroy())
        rows[0][1].focus_set()
        self.grab_set()

    def save(self):
        path = self.path.get().strip()
        if not path:
            messagebox.showerror("Missing path", "Type the folder path.", parent=self)
            return
        if not path.startswith("\\\\") and not messagebox.askyesno(
                "Unusual path", f"{path}\n\nis not a network share path (\\\\computer\\share). "
                "Save it anyway?", parent=self):
            return
        if self.pw1.get() != self.pw2.get():
            messagebox.showerror("Passwords differ", "The two passwords do not match.", parent=self)
            return
        new = NetworkTarget(path=path, test_station=self.station.get().strip() or None,
                            parser_type=self.parser.get() or "auto", enabled=self.enabled.get(),
                            username=self.user.get())
        if self.tab.save(self.target, new, self.pw1.get(), self.clear_pw.get()):
            self.destroy()


class PasswordDialog(tk.Toplevel):
    def __init__(self, tab: TargetsTab, path: str):
        super().__init__(tab)
        self.tab, self.path = tab, path
        self.title("Set password")
        self.transient(tab.winfo_toplevel())
        self.resizable(False, False)
        f = ttk.Frame(self, padding=12)
        f.pack(fill="both", expand=True)
        ttk.Label(f, text=path, font=("Segoe UI", 9, "bold")).grid(row=0, column=0, columnspan=2, sticky="w")
        self.pw1, self.pw2 = tk.StringVar(), tk.StringVar()
        ttk.Label(f, text="Password:").grid(row=1, column=0, sticky="w", pady=(8, 0))
        e = ttk.Entry(f, textvariable=self.pw1, show="*", width=32)
        e.grid(row=1, column=1, pady=(8, 0))
        ttk.Label(f, text="Repeat:").grid(row=2, column=0, sticky="w", pady=(6, 0))
        ttk.Entry(f, textvariable=self.pw2, show="*", width=32).grid(row=2, column=1, pady=(6, 0))
        ttk.Label(f, text="Leave both blank to remove the stored password.",
                  foreground="#666").grid(row=3, column=1, sticky="w")
        b = ttk.Frame(f)
        b.grid(row=4, column=0, columnspan=2, sticky="e", pady=(12, 0))
        ttk.Button(b, text="Save", command=self.save).pack(side="left", padx=6)
        ttk.Button(b, text="Cancel", command=self.destroy).pack(side="left")
        self.bind("<Return>", lambda ev: self.save())
        self.bind("<Escape>", lambda ev: self.destroy())
        e.focus_set()
        self.grab_set()

    def save(self):
        if self.pw1.get() != self.pw2.get():
            messagebox.showerror("Passwords differ", "The two passwords do not match.", parent=self)
            return
        if self.tab.store_password(self.path, self.pw1.get()):
            self.destroy()


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--db", default=str(settings.DB_PATH), help="database file (default: %(default)s)")
    args = p.parse_args(argv)
    if sys.platform == "win32":
        try:  # sharp text on high-DPI screens
            import ctypes
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except Exception:
            pass
    app = App(Path(args.db))
    app.mainloop()


if __name__ == "__main__":
    main()
