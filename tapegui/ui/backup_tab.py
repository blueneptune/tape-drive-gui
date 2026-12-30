"""Backup tab: saved jobs that copy a folder on disk to tape, only new/changed files."""
from __future__ import annotations

import datetime as dt
import os
from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (QAbstractItemView, QApplication, QCheckBox, QDialog, QDialogButtonBox,
                               QFileDialog, QFormLayout, QHBoxLayout, QHeaderView, QLabel, QLineEdit,
                               QListWidget, QListWidgetItem, QMessageBox, QPlainTextEdit, QProgressBar,
                               QPushButton, QSplitter, QTableWidget, QTableWidgetItem, QVBoxLayout,
                               QWidget)

from ..backup import (DEFAULT_EXCLUDES, BackupJob, BackupStore, Outcome, parse_excludes, preview,
                      run_backup, verify_run_on_tape)
from ..copier import fmt_bytes
from .browse_tab import folder_name_problem
from .tasks import Task

STATUS_TEXT = {
    "running": "Running", "done": "Done", "partial": "Done with problems",
    "needs-tape": "Waiting for next tape", "cancelled": "Cancelled", "failed": "Failed",
}


def fmt_time(ts: float) -> str:
    return dt.datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M") if ts else ""


def fmt_eta(seconds: float) -> str:
    s = int(seconds)
    return f"{s // 3600}:{s // 60 % 60:02}:{s % 60:02}"


class JobDialog(QDialog):
    def __init__(self, store: BackupStore, job: BackupJob | None, parent=None):
        super().__init__(parent)
        self.store, self.job = store, job
        self.setWindowTitle("Edit backup job" if job else "New backup job")
        self.resize(560, 480)
        form = QFormLayout(self)
        self.name = QLineEdit(job.name if job else "")
        self.source = QLineEdit(job.source if job else "")
        browse = QPushButton("Browse…")
        browse.clicked.connect(self._pick_source)
        row = QHBoxLayout()
        row.addWidget(self.source, 1)
        row.addWidget(browse)
        self.folder = QLineEdit(job.tape_folder if job else "")
        self.folder.setPlaceholderText("e.g. Photos  (each run goes in Photos/<date>)")
        self.excludes = QPlainTextEdit("\n".join(job.excludes if job else DEFAULT_EXCLUDES))
        self.verify = QCheckBox("Read every file back from tape and compare checksums "
                                "(safer, roughly doubles the time)")
        self.verify.setChecked(job.verify if job else True)
        form.addRow("Name:", self.name)
        form.addRow("Folder to back up:", row)
        form.addRow("Folder on tape:", self.folder)
        hint = QLabel("Skip anything matching these, one per line. A plain name (Thumbs.db, node_modules, "
                      "*.tmp) matches at any depth; a path with / (Projects/build) matches from the top "
                      "of the folder. Not case-sensitive.")
        hint.setWordWrap(True)
        hint.setStyleSheet("color: gray")
        form.addRow("Exclude:", self.excludes)
        form.addRow("", hint)
        form.addRow("", self.verify)
        if job:
            note = QLabel("Changing the folder to back up makes the next run copy everything again.")
            note.setStyleSheet("color: gray")
            form.addRow("", note)
        bb = QDialogButtonBox(QDialogButtonBox.Save | QDialogButtonBox.Cancel)
        bb.accepted.connect(self._save)
        bb.rejected.connect(self.reject)
        form.addRow(bb)
        self.saved_id = 0

    def _pick_source(self):
        d = QFileDialog.getExistingDirectory(self, "Folder to back up", self.source.text())
        if not d:
            return
        d = os.path.normpath(d)
        self.source.setText(d)
        base = Path(d).name or d.rstrip(":\\/").replace(":", "") + "-drive"
        if not self.folder.text().strip():
            self.folder.setText(base)
        if not self.name.text().strip():
            self.name.setText(base)

    def _save(self):
        name = self.name.text().strip()
        source = os.path.normpath(self.source.text().strip()) if self.source.text().strip() else ""
        folder = self.folder.text().strip().replace("\\", "/").strip("/")
        problem = None
        if not name:
            problem = "Give the job a name."
        elif any(j.name.lower() == name.lower() and (not self.job or j.id != self.job.id)
                 for j in self.store.jobs()):
            problem = f"There is already a job called “{name}”."
        elif not source or not os.path.isdir(source):
            problem = "Choose a folder to back up that exists."
        elif not folder:
            problem = "Choose a folder on tape (backups go into dated folders inside it)."
        else:
            for part in folder.split("/"):
                problem = folder_name_problem(part)
                if problem:
                    break
        if problem:
            QMessageBox.warning(self, self.windowTitle(), problem)
            return
        job = BackupJob(self.job.id if self.job else 0, name, source, folder,
                        parse_excludes(self.excludes.toPlainText()), self.verify.isChecked())
        self.saved_id = self.store.save_job(job)
        self.accept()


class ReportDialog(QDialog):
    def __init__(self, title: str, text: str, parent=None):
        super().__init__(parent)
        self.setWindowTitle(title)
        self.resize(720, 520)
        lay = QVBoxLayout(self)
        view = QPlainTextEdit(text)
        view.setReadOnly(True)
        view.setLineWrapMode(QPlainTextEdit.NoWrap)
        lay.addWidget(view)
        row = QHBoxLayout()
        copy = QPushButton("Copy")
        copy.clicked.connect(lambda: QApplication.clipboard().setText(text))
        save = QPushButton("Save…")
        save.clicked.connect(lambda: self._save(text))
        close = QPushButton("Close")
        close.clicked.connect(self.accept)
        row.addWidget(copy)
        row.addWidget(save)
        row.addStretch(1)
        row.addWidget(close)
        lay.addLayout(row)

    def _save(self, text: str):
        path, _ = QFileDialog.getSaveFileName(self, "Save report", "backup-report.txt", "Text (*.txt)")
        if path:
            Path(path).write_text(text, encoding="utf-8")


class BackupTab(QWidget):
    def __init__(self, ctx):
        super().__init__()
        self.ctx = ctx
        self.store = BackupStore(ctx.catalog)
        self.store.mark_stale_runs()
        self.task: Task | None = None
        self._then: list = []      # run once the current task has finished

        # ---- left: jobs
        self.jobs = QListWidget()
        self.jobs.currentItemChanged.connect(lambda *_: self.show_job())
        self.jobs.itemDoubleClicked.connect(lambda *_: self.edit_job())
        b_new, b_edit, b_del = QPushButton("New…"), QPushButton("Edit…"), QPushButton("Delete")
        b_new.clicked.connect(self.new_job)
        b_edit.clicked.connect(self.edit_job)
        b_del.clicked.connect(self.delete_job)
        self.job_buttons = [b_edit, b_del]
        jb = QHBoxLayout()
        for b in (b_new, b_edit, b_del):
            jb.addWidget(b)
        left = QWidget()
        ll = QVBoxLayout(left)
        ll.setContentsMargins(0, 0, 0, 0)
        ll.addWidget(QLabel("Backup jobs"))
        ll.addWidget(self.jobs, 1)
        ll.addLayout(jb)

        # ---- right: details, actions, progress, history
        self.details = QLabel("")
        self.details.setWordWrap(True)
        self.details.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.btn_run = QPushButton("Back up now")
        self.btn_run.setStyleSheet("font-weight: bold")
        self.btn_run.clicked.connect(self.start_backup)
        self.btn_preview = QPushButton("What would be copied?")
        self.btn_preview.clicked.connect(self.show_preview)
        acts = QHBoxLayout()
        acts.addWidget(self.btn_run)
        acts.addWidget(self.btn_preview)
        acts.addStretch(1)

        self.progress = QProgressBar()
        self.progress_label = QLabel("")
        self.progress_label.setWordWrap(True)
        self.btn_cancel = QPushButton("Cancel")
        self.btn_cancel.clicked.connect(lambda: self.task and self.task.cancel())
        prog = QHBoxLayout()
        prog.addWidget(self.progress, 2)
        prog.addWidget(self.progress_label, 3)
        prog.addWidget(self.btn_cancel)
        self.progress_box = QWidget()
        self.progress_box.setLayout(prog)
        self.progress_box.hide()

        self.history = QTableWidget(0, 8)
        self.history.setHorizontalHeaderLabels(
            ["Started", "Result", "Folder on tape", "Tapes", "Files", "Size", "Problems", "Verified"])
        self.history.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.history.setSelectionMode(QAbstractItemView.SingleSelection)
        self.history.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.history.verticalHeader().hide()
        self.history.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeToContents)
        self.history.horizontalHeader().setSectionResizeMode(2, QHeaderView.Stretch)
        self.history.itemSelectionChanged.connect(self._update_actions)
        self.history.itemDoubleClicked.connect(lambda *_: self.show_report())
        self.btn_report = QPushButton("Report…")
        self.btn_report.clicked.connect(self.show_report)
        self.btn_verify = QPushButton("Verify on mounted tape")
        self.btn_verify.setToolTip("Read this run's files back from the mounted tape and compare checksums")
        self.btn_verify.clicked.connect(self.verify_selected)
        hb = QHBoxLayout()
        hb.addWidget(QLabel("History"))
        hb.addStretch(1)
        hb.addWidget(self.btn_report)
        hb.addWidget(self.btn_verify)

        right = QWidget()
        rl = QVBoxLayout(right)
        rl.setContentsMargins(0, 0, 0, 0)
        self.details.setAlignment(Qt.AlignTop | Qt.AlignLeft)
        rl.addWidget(self.details)
        rl.addLayout(acts)
        rl.addWidget(self.progress_box)
        rl.addLayout(hb)
        rl.addWidget(self.history, 1)

        split = QSplitter()
        split.addWidget(left)
        split.addWidget(right)
        split.setStretchFactor(1, 3)
        split.setSizes([260, 800])
        lay = QVBoxLayout(self)
        lay.addWidget(split)
        self.refresh()

    # ------------------------------------------------------------ state

    def current_job(self) -> BackupJob | None:
        it = self.jobs.currentItem()
        return self.store.job(it.data(Qt.UserRole)) if it else None

    def selected_run_id(self) -> int | None:
        rows = self.history.selectionModel().selectedRows()
        return self.history.item(rows[0].row(), 0).data(Qt.UserRole) if rows else None

    def refresh(self, select_id: int | None = None):
        cur = select_id or (self.jobs.currentItem().data(Qt.UserRole) if self.jobs.currentItem() else None)
        self.jobs.blockSignals(True)
        self.jobs.clear()
        for j in self.store.jobs():
            it = QListWidgetItem(j.name)
            it.setData(Qt.UserRole, j.id)
            it.setToolTip(f"{j.source} → tape:/{j.tape_folder}")
            self.jobs.addItem(it)
            if j.id == cur:
                self.jobs.setCurrentItem(it)
        if self.jobs.currentItem() is None and self.jobs.count():
            self.jobs.setCurrentRow(0)
        self.jobs.blockSignals(False)
        self.show_job()

    def show_job(self):
        job = self.current_job()
        keep = self.selected_run_id()
        self.history.setRowCount(0)
        if not job:
            self.details.setText("No backup jobs yet. Click <b>New…</b> to pick a folder to back up to tape.")
            self._update_actions()
            return
        runs = self.store.runs(job.id)
        names = self.store.tape_names()
        lines = [f"<b>{job.name}</b>: <code>{job.source}</code> → tape folder "
                 f"<code>/{job.tape_folder}/&lt;date&gt;</code>",
                 f"Only new or changed files are copied. Skipping {len(job.excludes)} patterns. "
                 f"Verify after writing: {'on' if job.verify else 'off'}."]
        if not os.path.isdir(job.source):
            lines.append("<span style='color:#c0392b'>The folder to back up can't be found right now.</span>")
        pending = self.store.unfinished_run(job.id)
        if pending:
            used = ", ".join(names.get(t, "?") for t in pending.tapes) or "the last tape"
            lines.append(f"<span style='color:#b9770e'><b>Waiting for the next tape.</b> {used} filled up. "
                         "Eject it, insert another LTFS tape, mount it on the Browse tab, then click "
                         "<b>Continue on mounted tape</b>.</span>")
        elif runs:
            r = runs[0]
            lines.append(f"Last run {fmt_time(r.started_at)}: {STATUS_TEXT.get(r.status, r.status).lower()}, "
                         f"{r.files:,} files ({fmt_bytes(r.bytes)}).")
        self.details.setText("<br>".join(lines))
        for r in runs:
            row = self.history.rowCount()
            self.history.insertRow(row)
            problems = r.errors + r.verify_failed
            vals = [fmt_time(r.started_at), STATUS_TEXT.get(r.status, r.status),
                    f"/{job.tape_folder}/{r.folder}", ", ".join(names.get(t, "?") for t in r.tapes),
                    f"{r.files:,}", fmt_bytes(r.bytes), f"{problems:,}" if problems else "",
                    f"{r.verified:,}" if r.verified else ""]
            for col, v in enumerate(vals):
                it = QTableWidgetItem(v)
                if col in (4, 5, 6, 7):
                    it.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
                if col == 1 and r.status in ("partial", "failed", "needs-tape"):
                    it.setForeground(Qt.darkYellow if r.status == "needs-tape" else Qt.red)
                self.history.setItem(row, col, it)
            self.history.item(row, 0).setData(Qt.UserRole, r.id)
            if r.id == keep:
                self.history.selectRow(row)
        self._update_actions()

    def _update_actions(self):
        job = self.current_job()
        busy = self.task is not None
        self.btn_run.setText("Continue on mounted tape" if job and self.store.unfinished_run(job.id)
                             else "Back up now")
        self.btn_run.setEnabled(bool(job) and not busy)
        self.btn_preview.setEnabled(bool(job) and not busy)
        for b in self.job_buttons:
            b.setEnabled(bool(job) and not busy)
        has_run = self.selected_run_id() is not None
        self.btn_report.setEnabled(has_run)
        self.btn_verify.setEnabled(has_run and not busy)
        self.jobs.setEnabled(not busy)

    # ------------------------------------------------------------ jobs

    def new_job(self):
        dlg = JobDialog(self.store, None, self)
        if dlg.exec():
            self.refresh(dlg.saved_id)

    def edit_job(self):
        job = self.current_job()
        if job and not self.task:
            dlg = JobDialog(self.store, job, self)
            if dlg.exec():
                self.refresh(job.id)

    def delete_job(self):
        job = self.current_job()
        if not job or QMessageBox.question(
                self, "Delete job",
                f"Delete the backup job “{job.name}” and its history?\n\n"
                "Files already on tape stay there (and stay in the catalog). The catalog is backed up "
                "first, so this can be undone with Catalog file → Restore.") != QMessageBox.Yes:
            return
        self.store.delete_job(job.id)
        self.refresh()

    # ------------------------------------------------------------ running

    def _begin(self, task: Task, label: str, wrote_tape: bool = False):
        self.task = task
        self.progress.setRange(0, 0)
        self.progress_label.setText(label)
        self.progress_box.show()
        self.ctx.pause_polling(True)
        self._update_actions()
        self.ctx.browse_tab._update_actions()
        task.progress.connect(self._on_progress)

        def finished():
            self.task = None
            self.progress_box.hide()
            self.ctx.pause_polling(False)
            self.show_job()
            self.ctx.browse_tab.refresh_mount(reload=wrote_tape)
            then, self._then = self._then, []
            for fn in then:
                fn()
        task.finished.connect(finished)
        self.ctx.runner.start(task)

    def _on_progress(self, p):
        if p.phase == "scan":
            self.progress.setRange(0, 0)
            self.progress_label.setText(f"Looking for new and changed files… {p.files_done:,} files, "
                                        f"{fmt_bytes(p.done_bytes)}\n{p.current}")
            return
        self.progress.setRange(0, 1000)
        if p.total_bytes:
            self.progress.setValue(int(1000 * p.done_bytes / p.total_bytes))
        eta = ""
        if p.bytes_per_sec > 0:
            eta = f" · {fmt_eta((p.total_bytes - p.done_bytes) / p.bytes_per_sec)} left"
        verb = "Writing" if p.phase == "copy" else "Verifying"
        self.progress_label.setText(
            f"{verb} {p.files_done:,}/{p.files_total:,} files · {fmt_bytes(p.done_bytes)} of "
            f"{fmt_bytes(p.total_bytes)} · {fmt_bytes(p.bytes_per_sec)}/s{eta}\n{p.current}")

    def _ready(self, title: str) -> bool:
        busy = self.ctx.tape_busy()
        if busy:
            QMessageBox.information(self, title, busy + " Wait for it to finish.")
            return False
        if not self.ctx.ltfs.is_mounted():
            QMessageBox.information(self, title, "No LTFS tape is mounted. Insert a tape and click "
                                    "Assign / Mount on the Browse (LTFS) tab first.")
            return False
        return True

    def show_preview(self):
        job = self.current_job()
        if not job or self.task:
            return
        t = Task("preview", lambda task: preview(self.store, job, progress=task.report,
                                                 cancelled=task.is_cancelled), with_task=True)
        t.done.connect(lambda pv: QMessageBox.information(self, job.name, self._preview_text(job, pv)))
        t.failed.connect(lambda m: "cancel" not in m.lower() and QMessageBox.warning(self, job.name, m))
        self._begin(t, "Looking for new and changed files…")

    def _preview_text(self, job: BackupJob, pv) -> str:
        text = (f"{len(pv.files):,} files in {job.source}.\n"
                f"{len(pv.todo):,} new or changed ({fmt_bytes(pv.todo_bytes)}) would be copied; "
                f"{len(pv.files) - len(pv.todo):,} are already on tape.")
        usage = self.ctx.ltfs.usage() if self.ctx.ltfs.is_mounted() else None
        if usage:
            text += f"\n\nThe mounted tape has {fmt_bytes(usage[1])} free."
            if pv.todo_bytes > usage[1]:
                text += " That's not enough for all of it: you'll be asked for another tape when it fills."
        if pv.problems:
            text += f"\n\n{len(pv.problems)} items couldn't be read, e.g.\n" + "\n".join(pv.problems[:5])
        return text

    def start_backup(self):
        job = self.current_job()
        title = f"Back up “{job.name}”" if job else ""
        if not job or not self._ready(title):
            return
        if not os.path.isdir(job.source):
            QMessageBox.warning(self, title, f"The folder to back up can't be found:\n{job.source}")
            return
        pending = self.store.unfinished_run(job.id)
        tape = self.ctx.identify_mounted_tape("Backups are recorded against the tape they're on.")
        if not tape:
            return
        if pending and tape.id in pending.tapes and QMessageBox.question(
                self, title, f"Tape “{tape.display_name}” is the one that filled up during this backup. "
                "Continue on it anyway?") != QMessageBox.Yes:
            return
        t = Task("preview", lambda task: preview(self.store, job, progress=task.report,
                                                 cancelled=task.is_cancelled), with_task=True)
        t.done.connect(lambda pv: self._confirm_and_run(job, tape, pending, pv))
        t.failed.connect(lambda m: "cancel" not in m.lower() and QMessageBox.warning(self, title, m))
        self._begin(t, "Looking for new and changed files…")

    def _confirm_and_run(self, job: BackupJob, tape, pending, pv):
        # Runs from the preview task's done signal; the task is still "running"
        # until its finished signal, so start the backup once that has fired.
        title = f"Back up “{job.name}”"
        if not pv.todo and not pending:
            QMessageBox.information(self, title, f"Everything in {job.source} is already on tape "
                                    f"({len(pv.files):,} files). Nothing to do.")
            return
        barcode = f" (barcode {tape.barcode})" if tape.barcode and tape.barcode != tape.display_name else ""
        text = (f"Tape: “{tape.display_name}”{barcode}\n\n" + self._preview_text(job, pv) +
                ("\n\nThis continues the backup that filled the previous tape, into the same dated folder."
                 if pending else f"\n\nFiles go into /{job.tape_folder}/<today's date> on the tape."))
        if job.verify:
            text += "\nEach file is read back and checked after writing."
        if QMessageBox.question(self, title, text + "\n\nStart?") != QMessageBox.Yes:
            return
        self._after_task(lambda: self._run(job, tape, pending, pv))

    def _after_task(self, fn):
        """Call fn once the running task has finished. (A queued signal only reaches the slots
        connected when it was sent, so connecting to task.finished here could be too late.)"""
        if self.task:
            self._then.append(fn)
        else:
            fn()

    def _run(self, job: BackupJob, tape, pending, pv):
        if self.ctx.tape_busy() or not self.ctx.ltfs.is_mounted():
            QMessageBox.warning(self, job.name, "The tape is no longer available.")
            return
        root = self.ctx.ltfs.root()
        buf = int(self.ctx.config["copy_buffer_mib"]) << 20
        self.ctx.log(f"Backup “{job.name}”: {len(pv.todo):,} files ({fmt_bytes(pv.todo_bytes)}) "
                     f"→ tape “{tape.display_name}”")
        t = Task("backup", lambda task: run_backup(
            self.store, job, tape_id=tape.id, tape_root=root, usage=self.ctx.ltfs.usage,
            run_id=pending.id if pending else None, buffer_bytes=buf, progress=task.report,
            cancelled=task.is_cancelled, scanned=pv.scanned), with_task=True)
        t.done.connect(lambda out: self._finished(job, tape, out))
        t.failed.connect(lambda m: (self.ctx.log(f"Backup failed: {m}"),
                                    QMessageBox.warning(self, job.name, f"Backup failed: {m}")))
        self._begin(t, "Starting…", wrote_tape=True)

    def _finished(self, job: BackupJob, tape, out: Outcome):
        self.ctx.log(f"Backup “{job.name}”: {STATUS_TEXT.get(out.status, out.status)}: {out.copied:,} files "
                     f"({fmt_bytes(out.copied_bytes)}) written, {out.unchanged:,} unchanged, "
                     f"{len(out.errors)} errors" + (f", {out.verified:,} verified" if out.verified else "") +
                     (f", {len(out.verify_failed)} FAILED verification" if out.verify_failed else ""))
        for e in out.errors + out.verify_failed:
            self.ctx.log("  " + e)
        # Bring the catalog's view of this tape up to date (metadata only, no tape motion).
        if out.copied:
            self._after_task(lambda: self.ctx.index_tape(tape.serial, tape.barcode, tape.volume_name,
                                                         key=tape.key))
        if out.status == "needs-tape":
            QMessageBox.information(
                self, job.name,
                f"Tape “{tape.display_name}” is full. {out.copied:,} files ({fmt_bytes(out.copied_bytes)}) "
                f"were written to it.\n\n{out.remaining_files:,} files ({fmt_bytes(out.remaining_bytes)}) "
                "still need backing up. To carry on:\n\n"
                "1. On the Browse (LTFS) tab, click Eject.\n"
                "2. Write the barcode on this tape's label if it isn't there.\n"
                "3. Insert another tape (format it as LTFS if it's new) and click Assign / Mount.\n"
                "4. Come back here and click Continue on mounted tape.")
        elif out.status == "failed":
            QMessageBox.warning(
                self, job.name,
                f"{out.message}\n\nThe backup stopped rather than fail on every file. Nothing was lost; "
                "fix the problem and run it again. The report lists the files and errors.")
            self._after_task(lambda: self.show_report(out.run_id))
        elif out.status == "cancelled":
            QMessageBox.information(self, job.name, f"Backup cancelled. {out.copied:,} files were written and "
                                    "are recorded; the next run carries on from there.")
        else:
            self._after_task(lambda: self.show_report(out.run_id))

    # ------------------------------------------------------------ history

    def report_text(self, run_id: int) -> str:
        run = self.store.run(run_id)
        job = self.store.job(run.job_id) if run else None
        if not run or not job:
            return ""
        names = self.store.tape_names()
        files = self.store.run_files(run_id)
        lines = [f"Backup job: {job.name}",
                 f"Source:     {job.source}",
                 f"On tape:    /{job.tape_folder}/{run.folder}",
                 f"Started:    {fmt_time(run.started_at)}",
                 f"Finished:   {fmt_time(run.finished_at)}",
                 f"Result:     {STATUS_TEXT.get(run.status, run.status)}" + (f" ({run.message})"
                                                                            if run.message else ""),
                 "",
                 f"Files in source:     {run.source_files:,}",
                 f"Already on tape:     {run.unchanged:,}",
                 f"Written this run:    {run.files:,} ({fmt_bytes(run.bytes)})",
                 f"Verified:            {run.verified:,}",
                 f"Failed verification: {run.verify_failed:,}",
                 f"Errors:              {run.errors:,}", ""]
        for tid in run.tapes:
            on = [f for f in files if f[3] == tid]
            lines.append(f"Tape “{names.get(tid, '?')}”: {len(on):,} files, {fmt_bytes(sum(f[1] or 0 for f in on))}")
        bad = [f for f in files if f[5] in ("error", "verify-failed")]
        if bad:
            lines += ["", "Problems:"]
            lines += [f"  {f[0]}: {f[6] or f[5]}" for f in bad]
        return "\n".join(lines)

    def show_report(self, run_id: int | None = None):
        run_id = run_id or self.selected_run_id()
        if run_id:
            ReportDialog("Backup report", self.report_text(run_id), self).exec()

    def verify_selected(self):
        run_id = self.selected_run_id()
        if not run_id or not self._ready("Verify"):
            return
        tape = self.ctx.identify_mounted_tape("Verification needs to know which tape is mounted.")
        if not tape:
            return
        run = self.store.run(run_id)
        if tape.id not in run.tapes:
            names = self.store.tape_names()
            QMessageBox.information(self, "Verify", "None of this run's files are on the mounted tape. "
                                    "They're on: " + ", ".join(names.get(t, "?") for t in run.tapes))
            return
        buf = int(self.ctx.config["copy_buffer_mib"]) << 20
        root = self.ctx.ltfs.root()
        t = Task("verify", lambda task: verify_run_on_tape(
            self.store, run_id, tape.id, root, buffer_bytes=buf, progress=task.report,
            cancelled=task.is_cancelled), with_task=True)

        def done(res):
            ok, bad, elsewhere = res
            msg = f"{ok:,} files read back and matched."
            if bad:
                msg += f"\n\n{len(bad)} did NOT match or couldn't be read (the next backup run copies them " \
                       "again):\n" + "\n".join(bad[:20])
            if elsewhere:
                msg += f"\n\n{elsewhere:,} files of this run are on another tape; mount it to verify them."
            self.ctx.log(f"Verify: {ok} ok, {len(bad)} bad")
            (QMessageBox.warning if bad else QMessageBox.information)(self, "Verify", msg)
        t.done.connect(done)
        t.failed.connect(lambda m: "cancel" not in m.lower() and QMessageBox.warning(self, "Verify", m))
        self._begin(t, "Verifying…")
