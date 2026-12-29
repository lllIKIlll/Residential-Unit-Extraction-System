"""Desktop frontend for the local residential PDF workflow."""

import json
import os
import queue
import re
import sqlite3
import subprocess
import sys
import threading
import tkinter as tk
from contextlib import closing
from pathlib import Path
from tkinter import filedialog, font as tkfont, messagebox, simpledialog, ttk
from uuid import UUID, uuid4

from src.recognition_style import MODES as STYLE_MODES, make_style, read_style, write_style

ROOT = Path(__file__).resolve().parent
BG = "#eef3f7"
INK = "#142a40"
MUTED = "#43586c"
ACTIONS = {
    "运行提取": "run",
    "继续批次": "resume",
    "重新导出": "batch-export",
    "生成复核表": "review-export",
    "导入复核表": "review-import",
    "完成复核并导出": "finalize",
}
ARTIFACT_NAMES = {
    "analysis_summary": "住宅配对简易表",
    "analysis": "详细分析表",
    "review": "人工复核表",
    "review_summary": "复核结果简易表",
    "inspection": "图纸检查报告",
}


def artifacts(output_lines: list[str]) -> tuple[str | None, dict[str, Path]]:
    """Find files from this invocation, using a run manifest when published."""
    batch = None
    paths = {}
    for line in output_lines:
        match = re.fullmatch(r"批次 ID ([0-9a-f]{32})", line.strip())
        if match:
            batch = match[1]
            continue
        value = line.strip()
        try:
            file = Path(value)
            if not file.is_absolute() or not file.is_file():
                continue
            if file.name == "Run_Report.json":
                manifest = json.loads(file.read_text(encoding="utf-8"))
                batch = UUID(manifest["batch_id"]).hex
                for key in ARTIFACT_NAMES:
                    relative = manifest["artifacts"].get(key)
                    if relative:
                        candidate = file.parent / relative
                        if candidate.is_file():
                            paths[key] = candidate
            elif file.suffix.lower() == ".xlsx":
                paths["review"] = file
                summary = file.with_stem(file.stem + "_简易版")
                if summary.is_file():
                    paths["review_summary"] = summary
        except (OSError, ValueError, KeyError, TypeError):
            continue
    return batch, paths


class RecognitionStyleDialog(simpledialog.Dialog):
    """Edit a style with one or both kinds of example."""

    MODES = ("住宅号和房型编号", "仅有住宅号", "仅有房型编号")

    def __init__(self, parent, previous):
        self.numbers = tk.StringVar(parent, value=", ".join(previous.get("unit_numbers", ())))
        self.families = tk.StringVar(parent, value=", ".join(previous.get("unit_types", ())))
        mode = STYLE_MODES.index(previous.get("mode", "both"))
        self.mode = tk.IntVar(parent, value=mode)
        super().__init__(parent, title="识别样式")

    def body(self, parent):
        for index, label in enumerate(self.MODES):
            ttk.Radiobutton(parent, text=label, variable=self.mode, value=index,
                            command=self._update_fields).grid(row=0, column=index, sticky="w")
        ttk.Label(parent, text="多个示例用逗号分隔。支持 101、L1-A.01 等住宅号示例。").grid(
            row=1, columnspan=3, sticky="w", pady=8,
        )
        ttk.Label(parent, text="住宅号").grid(row=2, column=0, sticky="w")
        ttk.Label(parent, text="房型编号").grid(row=3, column=0, sticky="w")
        self.number_entry = ttk.Entry(parent, textvariable=self.numbers, width=38)
        self.family_entry = ttk.Entry(parent, textvariable=self.families, width=38)
        self.number_entry.grid(row=2, column=1, columnspan=2, sticky="ew")
        self.family_entry.grid(row=3, column=1, columnspan=2, sticky="ew")
        self._update_fields()
        return self.family_entry if self.mode.get() == 2 else self.number_entry

    def _update_fields(self):
        self.number_entry.configure(state="disabled" if self.mode.get() == 2 else "normal")
        self.family_entry.configure(state="disabled" if self.mode.get() == 1 else "normal")

    def validate(self):
        mode = self.mode.get()
        numbers = [] if mode == 2 else self.numbers.get().replace("，", ",").split(",")
        families = [] if mode == 1 else self.families.get().replace("，", ",").split(",")
        try:
            self.result = make_style(numbers, families, STYLE_MODES[mode])
        except ValueError as exc:
            messagebox.showerror("识别样式", str(exc), parent=self)
            return False
        return True


class Desktop:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.source = tk.StringVar()
        self.output = tk.StringVar(value=str(ROOT / "output"))
        self.project = tk.StringVar()
        self.recognition_style = tk.StringVar()
        self.database = tk.StringVar(value=str(ROOT / "database" / "inspection.sqlite3"))
        self.batch = tk.StringVar()
        self.status = tk.StringVar(value="请选择要处理的 PDF。")
        self.counts = tk.StringVar()
        self.events = queue.Queue()
        self.paths = {}
        self.log_dir = None
        self.log_offset = 0
        self.page_count = self.file_count = 0
        self.busy = False
        self.buttons = []
        self._build()
        root.protocol("WM_DELETE_WINDOW", self._close)
        root.after(150, self._poll)

    def _build(self):
        root = self.root
        root.title("住宅图纸配对")
        root.geometry("920x730")
        root.minsize(760, 630)
        root.configure(background=BG)

        style = ttk.Style()
        style.theme_use("clam")
        installed = set(tkfont.families(root))
        preferred = ("Microsoft YaHei UI", "PingFang SC", "Noto Sans CJK SC")
        default = tkfont.nametofont("TkDefaultFont").actual("family")
        font = (next((name for name in preferred if name in installed), default), 10)
        style.configure(".", font=font)
        style.configure("Base.TFrame", background=BG)
        style.configure("Card.TFrame", background="#ffffff")
        style.configure("Card.TLabel", background="#ffffff", foreground=INK)
        style.configure("Hint.TLabel", background=BG, foreground=MUTED)
        style.configure("TButton", padding=(10, 6))
        style.configure("Primary.TButton", background="#116c62", foreground="#ffffff", padding=(16, 8))
        style.map("Primary.TButton", background=[("disabled", "#738a87"), ("active", "#0d564e")])
        style.configure("TNotebook", background=BG, borderwidth=0)
        style.configure("TNotebook.Tab", padding=(14, 8))
        style.configure("Treeview", rowheight=25)

        header = tk.Frame(root, background=INK, padx=24, pady=15)
        header.pack(fill="x")
        ttk.Button(header, text="?", width=3, command=self._review_help).pack(side="right", anchor="n")
        tk.Label(header, text="住宅图纸配对", font=(font[0], 19, "bold"), background=INK,
                 foreground="white", anchor="w").pack(fill="x")
        tk.Label(header, text="从 PDF 提取住宅号与房型编号，导出 Excel 供复核",
                 font=font, background=INK, foreground="#d3e3ee", anchor="w").pack(fill="x", pady=(4, 0))

        body = ttk.Frame(root, style="Base.TFrame", padding=(22, 14))
        body.pack(fill="both", expand=True)
        tabs = ttk.Notebook(body)
        tabs.pack(fill="x")
        extract = ttk.Frame(tabs, style="Card.TFrame", padding=14)
        review = ttk.Frame(tabs, style="Card.TFrame", padding=14)
        tabs.add(extract, text="提取住宅")
        tabs.add(review, text="批次与复核")
        self._field(extract, 0, "PDF 来源", self.source, ("选 PDF", self._pick_pdf),
                    ("选文件夹", self._pick_source_dir))
        self._field(extract, 1, "项目名称", self.project)
        self._field(extract, 2, "输出目录", self.output, ("选择目录", self._pick_output))
        self._field(extract, 3, "识别样式", self.recognition_style,
                    ("选择", self._pick_style), ("新建或编辑", self._edit_style),
                    ("停用", lambda: self.recognition_style.set("")))
        self._action(extract, "运行提取", primary=True).grid(row=4, column=1, sticky="w", pady=(8, 0))

        self._field(review, 0, "批次 ID", self.batch)
        self._field(review, 1, "批次数据库", self.database, ("选择数据库", self._pick_database))
        self._field(review, 2, "输出目录", self.output, ("选择目录", self._pick_output))
        review_buttons = ttk.Frame(review, style="Card.TFrame")
        review_buttons.grid(row=3, column=0, columnspan=4, sticky="w", pady=(8, 0))
        for title in list(ACTIONS)[1:]:
            self._action(review_buttons, title).pack(side="left", padx=(0, 5))

        status_area = ttk.Frame(body, style="Base.TFrame")
        status_area.pack(fill="x", pady=(10, 8))
        ttk.Label(status_area, textvariable=self.status, style="Hint.TLabel").pack(side="left")
        ttk.Label(status_area, textvariable=self.counts, style="Hint.TLabel").pack(side="right")
        self.progress = ttk.Progressbar(body, mode="indeterminate")
        self.progress.pack(fill="x")

        panel = ttk.Frame(body, style="Base.TFrame")
        panel.pack(fill="both", expand=True, pady=(12, 0))
        self.files = ttk.Treeview(panel, columns=("kind", "path"), show="headings", height=5)
        self.files.heading("kind", text="结果文件")
        self.files.heading("path", text="文件名")
        self.files.column("kind", width=175, stretch=False)
        self.files.column("path", width=460)
        self.files.pack(fill="x")
        self.files.bind("<Double-1>", lambda _: self._open_selected())
        self.files.bind("<Return>", lambda _: self._open_selected())
        links = ttk.Frame(panel, style="Base.TFrame")
        links.pack(fill="x", pady=(6, 9))
        ttk.Button(links, text="打开选中文件", command=self._open_selected).pack(side="left")
        ttk.Button(links, text="打开输出目录", command=self._open_output).pack(side="left", padx=8)
        ttk.Label(panel, text="运行日志", style="Hint.TLabel").pack(anchor="w")
        log_frame = ttk.Frame(panel, style="Card.TFrame")
        log_frame.pack(fill="both", expand=True, pady=(4, 0))
        self.log = tk.Text(log_frame, height=5, wrap="word", state="disabled", bg="#ffffff",
                           fg=INK, relief="flat", padx=8, pady=6, font=font)
        scroll = ttk.Scrollbar(log_frame, command=self.log.yview)
        self.log.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        self.log.pack(side="left", fill="both", expand=True)

    def _field(self, parent, row, label, variable, *choices):
        parent.columnconfigure(1, weight=1)
        ttk.Label(parent, text=label, width=13, style="Card.TLabel").grid(row=row, column=0, sticky="w")
        ttk.Entry(parent, textvariable=variable).grid(row=row, column=1, sticky="ew", padx=(0, 7), pady=5)
        for i, (caption, command) in enumerate(choices, 2):
            button = ttk.Button(parent, text=caption, command=command)
            button.grid(row=row, column=i, sticky="ew", padx=2)
            self.buttons.append(button)

    def _action(self, parent, title, *, primary=False):
        button = ttk.Button(parent, text=title, command=lambda: self.start(ACTIONS[title]),
                            style="Primary.TButton" if primary else "TButton")
        self.buttons.append(button)
        return button

    def _set_source(self, value):
        if value:
            self.source.set(value)
            if not self.project.get().strip():
                path = Path(value)
                self.project.set(path.name if path.is_dir() else path.stem)

    def _pick_pdf(self):
        self._set_source(filedialog.askopenfilename(parent=self.root, filetypes=[("PDF", "*.pdf")]))

    def _pick_source_dir(self):
        self._set_source(filedialog.askdirectory(parent=self.root))

    def _pick_output(self):
        if value := filedialog.askdirectory(parent=self.root):
            self.output.set(value)

    def _pick_database(self):
        if value := filedialog.askopenfilename(
            parent=self.root, filetypes=[("SQLite", "*.sqlite3 *.sqlite *.db"), ("所有文件", "*")]
        ):
            self.database.set(value)

    def _review_help(self):
        messagebox.showinfo(
            "如何复核",
            "1. 运行提取后，打开结果列表中的「人工复核表」。\n\n"
            "2. 在第一张 Manual_Review 表按文件名、页码和原文对照 PDF。"
            "只需在最左列下拉选择「确认住宅号」「确认房型」「排除」或「待核」。"
            "暂不处理可留空。\n\n"
            "3. 保存 Excel，在「批次与复核」点「导入复核表」。"
            "继续复核时请打开导入后生成的新表。\n\n"
            "候选确认用于记录原文判定。需要登记住宅空间或核对整页数量时，"
            "请使用工作簿中的进阶复核表。",
            parent=self.root,
        )

    def _pick_style(self):
        path = filedialog.askopenfilename(parent=self.root, filetypes=[("JSON", "*.json")])
        if path:
            self.recognition_style.set(path)

    def _edit_style(self):
        """Collect examples and save a named, reusable JSON style."""
        selected = self.recognition_style.get().strip()
        try:
            previous = read_style(Path(selected)) if selected else {}
            style = RecognitionStyleDialog(self.root, previous).result
            if style is None:
                return
            path = filedialog.asksaveasfilename(
                parent=self.root, title="保存识别样式", defaultextension=".json",
                filetypes=[("JSON", "*.json")],
                initialfile=Path(selected).name if selected else "识别样式.json",
                initialdir=str(Path(selected).parent) if selected else None,
            )
            if path:
                write_style(Path(path), style)
                self.recognition_style.set(path)
        except (OSError, ValueError) as exc:
            messagebox.showerror("识别样式", str(exc), parent=self.root)

    def start(self, command):
        if self.busy:
            return
        if not self.output.get().strip() or not self.database.get().strip():
            messagebox.showerror("缺少路径", "请填写输出目录和批次数据库路径。", parent=self.root)
            return
        output = Path(self.output.get()).expanduser().absolute()
        database = Path(self.database.get()).expanduser().absolute()
        argv = [command, "--db", str(database), "--output", str(output)]
        if command == "run":
            source = Path(self.source.get()).expanduser().absolute()
            project = self.project.get().strip()
            valid = self.source.get().strip() and (
                source.is_dir() or (source.is_file() and source.suffix.lower() == ".pdf")
            )
            if not valid or not project:
                messagebox.showerror("缺少输入", "请选择 PDF 或文件夹，并填写项目名称。", parent=self.root)
                return
            argv.extend(("--input", str(source), "--project", project))
            if self.recognition_style.get().strip():
                argv.extend(("--recognition-style", self.recognition_style.get().strip()))
        elif not database.is_file():
            messagebox.showerror("找不到数据库", "请选择保存该批次的 SQLite 数据库。", parent=self.root)
            return
        elif command == "review-import":
            file = filedialog.askopenfilename(parent=self.root, filetypes=[("Excel", "*.xlsx")])
            if not file:
                return
            argv.extend(("--review-file", file))
        else:
            try:
                argv.extend(("--batch", UUID(self.batch.get().strip()).hex))
            except ValueError:
                messagebox.showerror("批次 ID 无效", "请填写 32 位批次 ID。", parent=self.root)
                return

        self.log_dir = ROOT / "logs" / "gui" / uuid4().hex
        argv.extend(("--logs", str(self.log_dir)))
        self.log_offset = self.file_count = self.page_count = 0
        self.counts.set("")
        self.busy = True
        self.status.set("正在运行，请稍候。")
        for button in self.buttons:
            button.state(["disabled"])
        self.progress.configure(mode="indeterminate", value=0)
        self.progress.start(12)
        self.log.configure(state="normal")
        self.log.delete("1.0", "end")
        self.log.configure(state="disabled")
        self.paths.clear()
        self.files.delete(*self.files.get_children())
        threading.Thread(target=self._invoke, args=(argv,), daemon=True).start()

    def _invoke(self, argv):
        lines = []
        code = 2
        try:
            with subprocess.Popen(
                [sys.executable, "-X", "utf8", "-u", str(ROOT / "main.py"), *argv],
                cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, encoding="utf-8", errors="replace",
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            ) as process:
                for line in process.stdout:
                    lines.append(line)
                    self.events.put(("line", line))
                code = process.wait()
        except OSError as exc:
            self.events.put(("line", f"{exc}\n"))
        batch, paths = artifacts(lines)
        if argv[0] == "review-import" and code == 0 and "review" in paths:
            database = Path(argv[argv.index("--db") + 1])
            try:
                with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as db:
                    row = db.execute(
                        "SELECT batch_id FROM review_packages WHERE package_id=?",
                        (paths["review"].parent.name,),
                    ).fetchone()
                    if row:
                        batch = row[0]
            except sqlite3.Error:
                pass
        self.events.put(("end", (argv[0], code, (batch, paths))))

    def _update_counts(self):
        if not self.log_dir:
            return
        log = next(self.log_dir.glob("*.jsonl"), None)
        if not log:
            return
        try:
            with log.open("rb") as stream:
                stream.seek(self.log_offset)
                for raw in stream:
                    if not raw.endswith(b"\n"):
                        break
                    self.log_offset += len(raw)
                    event = json.loads(raw)
                    self.page_count += event.get("action") == "page"
                    self.file_count += event.get("action") == "file"
        except (OSError, ValueError):
            return
        if self.file_count or self.page_count:
            self.counts.set(f"本次已处理 {self.file_count} 份文件 · {self.page_count} 页")

    def _poll(self):
        if self.busy:
            self._update_counts()
        while not self.events.empty():
            kind, value = self.events.get_nowait()
            if kind == "line":
                if match := re.fullmatch(r"批次 ID ([0-9a-f]{32})", value.strip()):
                    self.batch.set(match[1])
                self.log.configure(state="normal")
                self.log.insert("end", value)
                self.log.see("end")
                self.log.configure(state="disabled")
                continue
            command, code, (batch, self.paths) = value
            if batch:
                self.batch.set(batch)
            for key, title in ARTIFACT_NAMES.items():
                if key in self.paths:
                    self.files.insert("", "end", iid=key, values=(title, self.paths[key].name))
            if entries := self.files.get_children():
                self.files.selection_set(entries[0])
            self.busy = False
            self.progress.stop()
            self.progress.configure(mode="determinate", value=100 if code in (0, 1) else 0)
            for button in self.buttons:
                button.state(["!disabled"])
            if code == 0:
                message = "已完成，可打开结果。"
            elif code == 1 and command == "finalize":
                message = "仍有待复核内容，已导出当前结果。"
            elif code == 1:
                message = "部分文件处理失败，请查看检查报告。"
            else:
                message = "运行失败，请查看日志。"
            self.status.set(message)
        self.root.after(150, self._poll)

    def _open_selected(self):
        selection = self.files.selection()
        if selection:
            self._open(self.paths[selection[0]])

    def _open_output(self):
        first = next(iter(self.paths.values()), None)
        path = first.parent if first else Path(self.output.get()).expanduser()
        self._open(path)

    def _open(self, path):
        try:
            if not path.exists():
                raise OSError(f"路径不存在：{path}")
            if os.name == "nt":
                os.startfile(str(path))
            else:
                subprocess.Popen(["open" if sys.platform == "darwin" else "xdg-open", str(path)])
        except OSError as exc:
            messagebox.showerror("无法打开", str(exc), parent=self.root)

    def _close(self):
        if self.busy:
            messagebox.showinfo("正在处理", "当前批次仍在运行，完成后可关闭窗口。", parent=self.root)
        else:
            self.root.destroy()


def main():
    root = tk.Tk()
    Desktop(root)
    root.mainloop()


if __name__ == "__main__":
    main()
