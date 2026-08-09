#!/usr/bin/env python3
"""
Gitlam — a standalone, un-gated GitKraken-style git GUI.

Fundamentally a viewer over the git CLI: it polls git, renders the output, and
gives you buttons that run git commands. Git does the work; this is the shell
around it.

Panes
-----
* Top    : commit graph (visual DAG parsed from `git log --all --parents`).
* Right  : commit detail for the selected commit (`git show`).
* Bottom : a git-scoped terminal (accepts `git ...` only, streams live).
* Toolbar: fetch / pull / push / commit / branch / checkout / merge / stash /
           pop / undo / redo, plus Refresh and a guarded "Clear locks" button.

Refresh model
-------------
Poll-on-action + a manual Refresh button. Panes re-render after any button or
command. No timers, no inotify.

Clear locks
-----------
A dedicated button (only) runs the equivalent of
`find .git -name '*.lock' -delete`. It is guarded: it refuses if a git process
is currently touching this repo, and it asks for confirmation. It is NOT a git
verb, so it is deliberately absent from the terminal and from the AI pane.

AI pane
-------
Issues git commands through the lmstudio-commander MCP server (the same gate LM
Studio uses). Every command is checked by that gate before it runs; there is no
path to a raw shell around it. The AI is constrained to git verbs, and lock
clearing is excluded by construction (it is not a git command, and the gate
blocks `rm`/`find -delete` anyway).

Run:  python3 gitlam.py [/path/to/repo]
Deps: PyQt6  (already installed --user for this machine's python3)
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import urllib.request
import urllib.error
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from PyQt6.QtCore import Qt, QProcess, QThread, pyqtSignal, QRectF, QPointF
from PyQt6.QtGui import (
    QAction,
    QColor,
    QFont,
    QFontMetrics,
    QPainter,
    QPainterPath,
    QPen,
    QBrush,
    QSyntaxHighlighter,
    QTextCharFormat,
)
from PyQt6.QtWidgets import (
    QApplication,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMenu,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSplitter,
    QTextEdit,
    QToolBar,
    QVBoxLayout,
    QWidget,
)

# --------------------------------------------------------------------------- #
# Configuration                                                               #
# --------------------------------------------------------------------------- #

# The lmstudio-commander MCP server (the AI gate). Launch via its own venv so
# its dependencies resolve. This is the same server LM Studio uses.
COMMANDER_PY = "/home/lam/Documents/Lmstudio-commander/lmstudio-commander/.venv/bin/python"
COMMANDER_ARGS = ["-m", "lmstudio_commander"]

# LM Studio's local OpenAI-compatible server (Developer tab -> server on).
LMSTUDIO_BASE = "http://localhost:1234/v1"

# Visual constants for the commit graph.
ROW_H = 28          # pixels per commit row
COL_W = 16          # horizontal spacing between graph lanes
DOT_R = 5           # commit node radius
GRAPH_PAD = 12      # left padding before the first lane
DATE_W = 130        # right-hand date column width

# A small, stable palette for graph lanes.
LANE_COLORS = [
    "#4aa3ff", "#00c48c", "#ff8f3f", "#c678dd",
    "#e5c07b", "#e06c75", "#56b6c2", "#98c379",
]


def lane_color(key: str) -> QColor:
    """Deterministic colour for a lane, keyed by the sha it is carrying."""
    return QColor(LANE_COLORS[hash(key) % len(LANE_COLORS)])


# --------------------------------------------------------------------------- #
# Git backend — thin wrappers over the git CLI                                #
# --------------------------------------------------------------------------- #

@dataclass
class Commit:
    sha: str
    parents: list[str]
    refs: list[str]
    author: str
    date: str
    subject: str


@dataclass
class Row:
    """A laid-out commit row: node column + a snapshot of active lanes below."""
    commit: Commit
    col: int
    lanes_after: list[Optional[str]] = field(default_factory=list)
    expanded: bool = False


@dataclass
class FileRow:
    """A changed-file row shown indented beneath an expanded commit."""
    kind: str                 # 'commit_file' or 'workdir_file'
    key: str                  # parent commit sha, or WORKDIR
    col: int                  # parent commit's lane column (for the guide line)
    status: str               # single letter: A/M/D/R/?/…
    path: str
    staged: Optional[bool]    # None for commit files; True/False for workdir
    untracked: bool = False


def run_git(repo: str, args: list[str], timeout: float = 30.0) -> tuple[int, str]:
    """Run a git command synchronously; return (exit_code, combined_output)."""
    try:
        p = subprocess.run(
            ["git", *args],
            cwd=repo,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        return p.returncode, (p.stdout or "") + (p.stderr or "")
    except FileNotFoundError:
        return 127, "git not found on PATH"
    except subprocess.TimeoutExpired:
        return 124, f"git {' '.join(args)} timed out"


def is_git_repo(path: str) -> bool:
    if not path or not os.path.isdir(path):
        return False
    code, _ = run_git(path, ["rev-parse", "--is-inside-work-tree"])
    return code == 0


# One record separator that will not appear in commit metadata.
_SEP = "\x1f"
_PREFIX = "\x1eGL"  # start-of-record marker

# Sentinel sha for the synthetic "uncommitted changes" node (like GitKraken's
# WIP node). Never collides with a real 40-char git sha.
WORKDIR = "WORKDIR"


def head_sha(repo: str) -> Optional[str]:
    code, out = run_git(repo, ["rev-parse", "HEAD"])
    return out.strip() if code == 0 else None


def workdir_node(repo: str) -> Optional[Commit]:
    """Return a synthetic Commit for the dirty working tree, or None if clean."""
    code, out = run_git(repo, ["status", "--porcelain"])
    if code != 0:
        return None
    lines = [ln for ln in out.split("\n") if ln.strip()]
    if not lines:
        return None
    n = len(lines)
    subject = f"● Uncommitted changes ({n} file{'s' if n != 1 else ''})"
    head = head_sha(repo)
    parents = [head] if head else []
    return Commit(WORKDIR, parents, [], "", "• working tree", subject)


def load_commits(repo: str, limit: int = 1000) -> list[Commit]:
    """Parse `git log --all --parents` into Commit records (newest first)."""
    fmt = _PREFIX + _SEP.join(["%H", "%P", "%D", "%an", "%ad", "%s"])
    code, out = run_git(
        repo,
        [
            "log", "--all", "--parents", "--date-order",
            f"--max-count={limit}",
            "--date=format:%Y-%m-%d %H:%M",
            f"--pretty=format:{fmt}",
        ],
    )
    if code != 0:
        return []

    commits: list[Commit] = []
    for rec in out.split(_PREFIX):
        rec = rec.strip("\n")
        if not rec:
            continue
        parts = rec.split(_SEP)
        if len(parts) < 6:
            continue
        sha, parents_s, refs_s, author, date, subject = parts[:6]
        parents = [p for p in parents_s.split() if p]
        refs = [r.strip() for r in refs_s.split(",") if r.strip()]
        commits.append(Commit(sha, parents, refs, author, date, subject))
    return commits


def layout_graph(commits: list[Commit]) -> list[Row]:
    """
    Assign each commit a lane (column) and snapshot the active lanes below it.

    Classic lane-assignment: walk the commits top-to-bottom (newest first),
    keeping a list of "active lanes" where each entry holds the sha the lane is
    waiting to draw next. When we reach that commit it takes the lane; the lane
    is then handed to the commit's first parent, and extra parents (merges) open
    new lanes. Drawing later compares consecutive rows' snapshots to connect the
    dots.
    """
    lanes: list[Optional[str]] = []
    rows: list[Row] = []

    for c in commits:
        # Find (or open) this commit's column.
        if c.sha in lanes:
            col = lanes.index(c.sha)
        else:
            col = lanes.index(None) if None in lanes else len(lanes)
            if col == len(lanes):
                lanes.append(None)
            lanes[col] = c.sha

        # Any other lane also waiting on this sha merges into `col`.
        for j in range(len(lanes)):
            if j != col and lanes[j] == c.sha:
                lanes[j] = None

        # Hand the lane to the first parent; open lanes for extra parents.
        if c.parents:
            lanes[col] = c.parents[0]
            for p in c.parents[1:]:
                if p in lanes:
                    continue
                if None in lanes:
                    lanes[lanes.index(None)] = p
                else:
                    lanes.append(p)
        else:
            lanes[col] = None

        while lanes and lanes[-1] is None:
            lanes.pop()

        rows.append(Row(commit=c, col=col, lanes_after=list(lanes)))

    return rows


def commit_files(repo: str, sha: str) -> list[tuple[str, str]]:
    """Changed files in a commit: list of (status_letter, path)."""
    code, out = run_git(repo, ["show", "--name-status", "--pretty=format:", sha])
    files: list[tuple[str, str]] = []
    if code != 0:
        return files
    for ln in out.strip().split("\n"):
        ln = ln.rstrip("\n")
        if not ln.strip():
            continue
        parts = ln.split("\t")
        status = parts[0][0] if parts[0] else "?"
        path = parts[-1]  # for renames (R old new) the new name is last
        files.append((status, path))
    return files


def workdir_files(repo: str) -> list[dict]:
    """
    Working-tree changes from `git status --porcelain`. Each entry:
    {path, status, staged: bool, untracked: bool}.
    """
    code, out = run_git(repo, ["status", "--porcelain"])
    files: list[dict] = []
    if code != 0:
        return files
    for ln in out.split("\n"):
        if len(ln) < 3:
            continue
        x, y, path = ln[0], ln[1], ln[3:]
        if " -> " in path:  # rename: "old -> new"
            path = path.split(" -> ", 1)[1]
        path = path.strip('"')
        untracked = x == "?" and y == "?"
        staged = x not in (" ", "?")
        status = "?" if untracked else (x if staged else y)
        files.append(
            {"path": path, "status": status, "staged": staged, "untracked": untracked}
        )
    return files


def file_diff_commit(repo: str, sha: str, path: str) -> str:
    """Diff for a single path in a past commit."""
    _c, out = run_git(repo, ["show", "--format=", sha, "--", path])
    return out.strip("\n") or "(no textual diff)"


def file_diff_workdir(repo: str, path: str, staged: bool) -> str:
    """Diff for a single working-tree path, staged or unstaged."""
    if staged:
        _c, out = run_git(repo, ["diff", "--staged", "--", path])
        return out.strip("\n") or "(no staged diff)"
    _c, out = run_git(repo, ["diff", "--", path])
    if out.strip():
        return out.strip("\n")
    # Untracked / no tracked diff: show the whole file as an addition.
    _c2, out2 = run_git(repo, ["diff", "--no-index", "--", os.devnull, path])
    return out2.strip("\n") or "(no diff)"


# --------------------------------------------------------------------------- #
# Commit graph widget                                                         #
# --------------------------------------------------------------------------- #

class GraphView(QWidget):
    """
    Custom-painted commit graph with an expandable file tree.

    Rows are heterogeneous: `Row` (a commit) or `FileRow` (a changed file shown
    indented beneath an expanded commit). Graph lanes/edges are computed over the
    commit rows only; a lane simply spans straight through any file rows sitting
    between two commits.
    """

    commitSelected = pyqtSignal(str)          # commit sha
    fileClicked = pyqtSignal(object)          # FileRow
    toggleExpand = pyqtSignal(str)            # key (sha / WORKDIR)
    toggleStage = pyqtSignal(str)             # working-tree path
    contextRequested = pyqtSignal(object, object)  # (item, global QPoint)

    def __init__(self) -> None:
        super().__init__()
        self.items: list = []                 # Row | FileRow
        self.selected = -1
        self.setMouseTracking(True)
        self.setFont(QFont("monospace", 9))
        self._max_lanes = 1

    def set_items(self, items: list) -> None:
        self.items = items
        commit_rows = [it for it in items if isinstance(it, Row)]
        self._max_lanes = max(
            (len(r.lanes_after) for r in commit_rows), default=1
        )
        self._max_lanes = max(
            self._max_lanes, max((r.col + 1 for r in commit_rows), default=1)
        )
        self.selected = -1
        self.setMinimumHeight(len(items) * ROW_H + 8)
        self.updateGeometry()
        self.update()

    # -- geometry -----------------------------------------------------------
    def _graph_px(self) -> int:
        return GRAPH_PAD + (self._max_lanes + 1) * COL_W

    def _lane_x(self, col: int) -> float:
        return GRAPH_PAD + col * COL_W + COL_W / 2

    def _row_y(self, i: int) -> float:
        return i * ROW_H + ROW_H / 2

    def _triangle_rect(self, i: int) -> QRectF:
        return QRectF(self._graph_px() + 2, i * ROW_H + 8, 12, 12)

    def _checkbox_rect(self, i: int) -> QRectF:
        # file rows are indented; the checkbox sits at the indent.
        return QRectF(self._graph_px() + 20, i * ROW_H + 8, 13, 13)

    # -- interaction --------------------------------------------------------
    def mousePressEvent(self, e) -> None:  # noqa: N802
        i = int(e.position().y() // ROW_H)
        if not (0 <= i < len(self.items)):
            return
        item = self.items[i]
        pos = e.position()

        if isinstance(item, Row):
            if self._triangle_rect(i).adjusted(-4, -4, 20, 6).contains(pos):
                self.toggleExpand.emit(item.commit.sha)
                return
            self.selected = i
            self.update()
            self.commitSelected.emit(item.commit.sha)
            return

        # FileRow
        if item.kind == "workdir_file" and self._checkbox_rect(i).adjusted(
            -3, -3, 6, 6
        ).contains(pos):
            self.toggleStage.emit(item.path)
            return
        self.selected = i
        self.update()
        self.fileClicked.emit(item)

    def contextMenuEvent(self, e) -> None:  # noqa: N802
        # QContextMenuEvent exposes pos()/globalPos() (not position()).
        i = int(e.pos().y() // ROW_H)
        if 0 <= i < len(self.items):
            self.selected = i
            self.update()
            self.contextRequested.emit(self.items[i], e.globalPos())

    # -- painting -----------------------------------------------------------
    def paintEvent(self, _e) -> None:  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        fm = QFontMetrics(self.font())
        w = self.width()

        if 0 <= self.selected < len(self.items):
            p.fillRect(0, self.selected * ROW_H, w, ROW_H, QColor("#2c313c"))

        # Map each commit row to its item index, then draw edges between
        # consecutive commit rows (spanning any file rows between them).
        commit_idx = [i for i, it in enumerate(self.items) if isinstance(it, Row)]
        for a, b in zip(commit_idx, commit_idx[1:]):
            ra, rb = self.items[a], self.items[b]
            y0, y1 = self._row_y(a), self._row_y(b)
            for j, sha in enumerate(ra.lanes_after):
                if sha is None:
                    continue
                if rb.commit.sha == sha:
                    tcol = rb.col
                elif sha in rb.lanes_after:
                    tcol = rb.lanes_after.index(sha)
                else:
                    continue
                self._draw_edge(p, self._lane_x(j), y0, self._lane_x(tcol), y1, sha)

        for i, item in enumerate(self.items):
            if isinstance(item, Row):
                self._paint_commit(p, fm, w, i, item)
            else:
                self._paint_file(p, fm, w, i, item)

        p.end()

    def _paint_commit(self, p, fm, w, i, row: Row) -> None:
        x = self._lane_x(row.col)
        y = self._row_y(i)
        if row.commit.sha == WORKDIR:
            p.setPen(QPen(QColor("#e5c07b"), 2, Qt.PenStyle.DashLine))
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.drawEllipse(QPointF(x, y), DOT_R + 1, DOT_R + 1)
        else:
            col = lane_color(row.commit.sha)
            p.setPen(QPen(col.darker(130), 2))
            p.setBrush(QBrush(col))
            p.drawEllipse(QPointF(x, y), DOT_R, DOT_R)

        # disclosure triangle
        tri = self._triangle_rect(i)
        p.setPen(QColor("#9aa4b4"))
        p.setBrush(QColor("#9aa4b4"))
        cx, cy = tri.center().x(), tri.center().y()
        if row.expanded:
            pts = [QPointF(cx - 4, cy - 2), QPointF(cx + 4, cy - 2), QPointF(cx, cy + 4)]
        else:
            pts = [QPointF(cx - 2, cy - 4), QPointF(cx - 2, cy + 4), QPointF(cx + 4, cy)]
        p.drawPolygon(*pts)

        y_top = i * ROW_H
        baseline = y_top + (ROW_H + fm.ascent() - fm.descent()) // 2
        xt = self._graph_px() + 20

        c = row.commit
        for ref in c.refs:
            chip = self._chip_text(ref)
            cw = fm.horizontalAdvance(chip) + 12
            rect = QRectF(xt, y_top + 5, cw, ROW_H - 10)
            bg = QColor("#3b4252")
            if "HEAD" in ref:
                bg = QColor("#4a6b3f")
            elif ref.startswith("tag:"):
                bg = QColor("#6b5b3f")
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(bg)
            p.drawRoundedRect(rect, 4, 4)
            p.setPen(QColor("#e5e9f0"))
            p.drawText(rect, Qt.AlignmentFlag.AlignCenter, chip)
            xt += cw + 5

        avail = w - DATE_W - 12 - xt
        subject = c.subject
        if avail > 20:
            subject = fm.elidedText(subject, Qt.TextElideMode.ElideRight, int(avail))
        p.setPen(QColor("#e5c07b") if c.sha == WORKDIR else QColor("#d8dee9"))
        p.drawText(int(xt), int(baseline), subject)

        p.setPen(QColor("#7a8494"))
        date_rect = QRectF(w - DATE_W - 8, y_top, DATE_W, ROW_H)
        p.drawText(
            date_rect,
            int(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter),
            c.date,
        )

    _STATUS_COLORS = {
        "A": "#98c379", "M": "#e5c07b", "D": "#e06c75",
        "R": "#56b6c2", "?": "#7a8494",
    }

    def _paint_file(self, p, fm, w, i, fr: FileRow) -> None:
        # faint guide line continuing the parent's lane through this row
        lx = self._lane_x(fr.col)
        p.setPen(QPen(QColor("#3b4252"), 2))
        p.drawLine(QPointF(lx, i * ROW_H), QPointF(lx, i * ROW_H + ROW_H))

        y_top = i * ROW_H
        baseline = y_top + (ROW_H + fm.ascent() - fm.descent()) // 2
        x = self._graph_px() + 20

        if fr.kind == "workdir_file":
            box = self._checkbox_rect(i)
            p.setPen(QPen(QColor("#7a8494"), 1))
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.drawRoundedRect(box, 2, 2)
            if fr.staged:
                p.setPen(QPen(QColor("#98c379"), 2))
                p.drawLine(
                    QPointF(box.left() + 2, box.center().y()),
                    QPointF(box.center().x(), box.bottom() - 2),
                )
                p.drawLine(
                    QPointF(box.center().x(), box.bottom() - 2),
                    QPointF(box.right() - 1, box.top() + 2),
                )
            x = box.right() + 8

        # status letter
        p.setPen(QColor(self._STATUS_COLORS.get(fr.status, "#7a8494")))
        p.drawText(int(x), int(baseline), fr.status)
        x += 16

        avail = w - 12 - x
        path = fr.path
        if avail > 20:
            path = fm.elidedText(path, Qt.TextElideMode.ElideLeft, int(avail))
        p.setPen(QColor("#c8ceda"))
        p.drawText(int(x), int(baseline), path)

    def _draw_edge(self, p, x0, y0, x1, y1, sha) -> None:
        p.setPen(QPen(lane_color(sha), 2))
        if abs(x0 - x1) < 0.5:
            p.drawLine(QPointF(x0, y0), QPointF(x1, y1))
        else:
            path = QPainterPath(QPointF(x0, y0))
            midy = (y0 + y1) / 2
            path.cubicTo(QPointF(x0, midy), QPointF(x1, midy), QPointF(x1, y1))
            p.drawPath(path)

    @staticmethod
    def _chip_text(ref: str) -> str:
        ref = ref.replace("HEAD -> ", "")
        if ref.startswith("tag:"):
            return "⚑ " + ref[4:].strip()
        return ref


# --------------------------------------------------------------------------- #
# Streaming command runner (QProcess) — used by toolbar + terminal            #
# --------------------------------------------------------------------------- #

class GitProcess(QWidget):
    """A tiny streaming git runner. Emits lines as they arrive; signals done."""

    output = pyqtSignal(str)
    finished = pyqtSignal(int)

    def __init__(self, repo: str) -> None:
        super().__init__()
        self.repo = repo
        self.proc: Optional[QProcess] = None

    def busy(self) -> bool:
        return self.proc is not None and self.proc.state() != QProcess.ProcessState.NotRunning

    def run(self, args: list[str]) -> bool:
        if self.busy():
            self.output.emit("[busy] a git command is already running\n")
            return False
        self.proc = QProcess(self)
        self.proc.setWorkingDirectory(self.repo)
        self.proc.setProcessChannelMode(QProcess.ProcessChannelMode.MergedChannels)
        self.proc.readyReadStandardOutput.connect(self._read)
        self.proc.finished.connect(self._done)
        self.output.emit("$ git " + " ".join(args) + "\n")
        self.proc.start("git", args)
        return True

    def _read(self) -> None:
        if self.proc:
            data = bytes(self.proc.readAllStandardOutput()).decode(errors="replace")
            if data:
                self.output.emit(data)

    def _done(self, code: int, _status) -> None:
        self.output.emit(f"\n[exit {code}]\n")
        self.finished.emit(code)
        self.proc = None


# --------------------------------------------------------------------------- #
# Bottom pane — git-scoped terminal                                           #
# --------------------------------------------------------------------------- #

class GitTerminal(QWidget):
    """A prompt that accepts git commands only and streams their output."""

    ran = pyqtSignal()  # fired after a command completes -> refresh panes

    def __init__(self, repo: str) -> None:
        super().__init__()
        self.repo = repo
        self.runner = GitProcess(repo)
        self.runner.output.connect(self._append)
        self.runner.finished.connect(lambda _c: self.ran.emit())

        self.view = QPlainTextEdit(readOnly=True)
        self.view.setFont(QFont("monospace", 9))
        self.input = QLineEdit()
        self.input.setPlaceholderText("git …  (git commands only)")
        self.input.returnPressed.connect(self._submit)

        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        row.addWidget(QLabel("git-scoped ›"))
        row.addWidget(self.input, 1)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(4, 4, 4, 4)
        lay.addWidget(self.view, 1)
        lay.addLayout(row)

    def set_repo(self, repo: str) -> None:
        self.repo = repo
        self.runner.repo = repo

    def _append(self, text: str) -> None:
        self.view.moveCursor(self.view.textCursor().MoveOperation.End)
        self.view.insertPlainText(text)
        self.view.moveCursor(self.view.textCursor().MoveOperation.End)

    def _submit(self) -> None:
        text = self.input.text().strip()
        if not text:
            return
        tokens = text.split()
        if tokens[0] != "git":
            self._append(f"$ {text}\n[blocked] this terminal runs git commands only\n")
            self.input.clear()
            return
        self.input.clear()
        self.runner.run(tokens[1:])


# --------------------------------------------------------------------------- #
# Right pane — commit detail                                                  #
# --------------------------------------------------------------------------- #

class DiffHighlighter(QSyntaxHighlighter):
    """Line-prefix diff colouring: additions, deletions, hunks, headers."""

    def __init__(self, doc) -> None:
        super().__init__(doc)
        self._add = self._fmt("#98c379")
        self._del = self._fmt("#e06c75")
        self._hunk = self._fmt("#56b6c2")
        self._hdr = self._fmt("#7a8494", bold=True)

    @staticmethod
    def _fmt(color: str, bold: bool = False) -> QTextCharFormat:
        f = QTextCharFormat()
        f.setForeground(QColor(color))
        if bold:
            f.setFontWeight(QFont.Weight.Bold)
        return f

    def highlightBlock(self, text: str) -> None:  # noqa: N802
        if text.startswith("@@"):
            self.setFormat(0, len(text), self._hunk)
        elif text.startswith(("+++", "---", "diff ", "index ", "new file",
                              "deleted file", "rename ", "similarity ")):
            self.setFormat(0, len(text), self._hdr)
        elif text.startswith("+"):
            self.setFormat(0, len(text), self._add)
        elif text.startswith("-"):
            self.setFormat(0, len(text), self._del)


class DetailPane(QPlainTextEdit):
    def __init__(self, repo: str) -> None:
        super().__init__(readOnly=True)
        self.repo = repo
        self.setFont(QFont("monospace", 9))
        self.setPlaceholderText("Select a commit or file to see details.")
        self.highlighter = DiffHighlighter(self.document())

    def set_repo(self, repo: str) -> None:
        self.repo = repo

    def show_file_diff(self, fr: FileRow) -> None:
        if fr.kind == "commit_file":
            header = f"{fr.status}  {fr.path}   ({fr.key[:8]})\n\n"
            diff = file_diff_commit(self.repo, fr.key, fr.path)
        else:
            state = "staged" if fr.staged else "unstaged"
            header = f"{fr.status}  {fr.path}   (working tree, {state})\n\n"
            diff = file_diff_workdir(self.repo, fr.path, bool(fr.staged))
        self.setPlainText(header + diff)

    def show_workdir(self) -> None:
        """Detail view for the synthetic 'uncommitted changes' node."""
        _c, status = run_git(self.repo, ["status"])
        _s, staged = run_git(self.repo, ["diff", "--staged", "--stat"])
        _u, unstaged = run_git(self.repo, ["diff", "--stat"])
        parts = [
            "WORKING TREE — uncommitted changes",
            "",
            status.rstrip(),
            "",
            "staged (git diff --staged --stat):",
            staged.rstrip() or "  (none)",
            "",
            "unstaged (git diff --stat):",
            unstaged.rstrip() or "  (none)",
        ]
        self.setPlainText("\n".join(parts))

    def show_commit(self, sha: str) -> None:
        code, meta = run_git(
            self.repo,
            ["show", "-s", "--pretty=format:%H%n%an <%ae>%n%ad%n%P%n%s%n%n%b", sha],
        )
        _c2, files = run_git(
            self.repo, ["show", "--name-status", "--pretty=format:", sha]
        )
        if code != 0:
            self.setPlainText(meta)
            return

        lines = meta.split("\n")
        full = lines[0] if lines else sha
        author = lines[1] if len(lines) > 1 else ""
        date = lines[2] if len(lines) > 2 else ""
        parents = lines[3] if len(lines) > 3 else ""
        body = "\n".join(lines[4:]).strip()

        parts = [
            f"commit  {full}",
            f"author  {author}",
            f"date    {date}",
            f"parents {parents or '(root)'}",
            "",
            body,
            "",
            "changed files:",
        ]
        for fl in files.strip().split("\n"):
            if fl.strip():
                parts.append("  " + fl.strip())
        self.setPlainText("\n".join(parts))


# --------------------------------------------------------------------------- #
# Commit composer — message box + Commit button                               #
# --------------------------------------------------------------------------- #

class CommitPanel(QWidget):
    """
    Write a commit message and commit what is staged.

    The tree checkboxes are the single source of truth for staging. "Stage all"
    and "Unstage all" here just tick / untick everything; Commit commits only
    what is staged (no blanket `git add -A`).
    """

    commitRequested = pyqtSignal(str, str)   # subject, body
    stageAllRequested = pyqtSignal()
    unstageAllRequested = pyqtSignal()

    def __init__(self) -> None:
        super().__init__()
        self.msg = QPlainTextEdit()
        self.msg.setFont(QFont("monospace", 9))
        self.msg.setPlaceholderText(
            "Commit summary (first line)\n\nExtended description (optional)…"
        )

        self.stage_all_btn = QPushButton("Stage all")
        self.stage_all_btn.clicked.connect(self.stageAllRequested)
        self.unstage_all_btn = QPushButton("Unstage all")
        self.unstage_all_btn.clicked.connect(self.unstageAllRequested)
        self.btn = QPushButton("Commit")
        self.btn.clicked.connect(self._emit)

        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        row.addWidget(self.stage_all_btn)
        row.addWidget(self.unstage_all_btn)
        row.addStretch(1)
        row.addWidget(self.btn)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(4, 4, 4, 4)
        lay.addWidget(QLabel("Commit message (commits staged changes)"))
        lay.addWidget(self.msg, 1)
        lay.addLayout(row)

    def _emit(self) -> None:
        text = self.msg.toPlainText().strip("\n")
        lines = text.split("\n")
        subject = lines[0].strip() if lines else ""
        body = "\n".join(lines[1:]).strip()
        self.commitRequested.emit(subject, body)

    def clear_message(self) -> None:
        self.msg.clear()


# --------------------------------------------------------------------------- #
# AI pane — natural language -> git, via the lmstudio-commander gate           #
# --------------------------------------------------------------------------- #

# git subcommands the AI is allowed to invoke through the gate: reads and safe
# mutations only. History-rewriting / discarding verbs are excluded on purpose —
# same human-only principle as Clear locks. Anything that isn't git never
# appears here at all.
ALLOWED_GIT = {
    "status", "log", "show", "diff", "branch", "tag", "remote", "fetch",
    "pull", "push", "checkout", "switch", "merge", "stash", "add",
    "commit", "describe", "rev-parse", "shortlog", "blame", "ls-files", "config",
}

# Explicitly denied to the AI even if someone widens ALLOWED_GIT: destructive /
# history-rewriting verbs stay human-only (buttons + confirm dialogs).
DENIED_GIT = {
    "reset", "rebase", "revert", "cherry-pick", "clean", "restore",
    "gc", "reflog", "filter-branch", "update-ref", "prune",
}


class McpClient:
    """Minimal MCP stdio client: spawn commander, handshake, call tools."""

    def __init__(self, py: str, args: list[str]) -> None:
        self.proc = subprocess.Popen(
            [py, *args],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            bufsize=1,
        )
        self._id = 0
        self._handshake()

    def _send(self, obj: dict) -> None:
        assert self.proc.stdin
        self.proc.stdin.write(json.dumps(obj) + "\n")
        self.proc.stdin.flush()

    def _read(self) -> dict:
        assert self.proc.stdout
        while True:
            line = self.proc.stdout.readline()
            if not line:
                raise RuntimeError("commander closed the connection")
            line = line.strip()
            if not line:
                continue
            try:
                return json.loads(line)
            except json.JSONDecodeError:
                continue  # skip any non-JSON banner lines

    def _rpc(self, method: str, params: dict) -> dict:
        self._id += 1
        rid = self._id
        self._send({"jsonrpc": "2.0", "id": rid, "method": method, "params": params})
        while True:
            msg = self._read()
            if msg.get("id") == rid:
                if "error" in msg:
                    raise RuntimeError(str(msg["error"]))
                return msg.get("result", {})

    def _handshake(self) -> None:
        self._rpc(
            "initialize",
            {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "gitlam", "version": "1.0"},
            },
        )
        self._send({"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}})

    def call(self, name: str, arguments: dict) -> str:
        result = self._rpc("tools/call", {"name": name, "arguments": arguments})
        chunks = []
        for item in result.get("content", []):
            if item.get("type") == "text":
                chunks.append(item.get("text", ""))
        return "\n".join(chunks) if chunks else json.dumps(result)

    def close(self) -> None:
        try:
            if self.proc.stdin:
                self.proc.stdin.close()
            self.proc.terminate()
            self.proc.wait(timeout=3)
        except Exception:
            try:
                self.proc.kill()
            except Exception:
                pass


class AiWorker(QThread):
    """Runs one AI request end-to-end off the UI thread."""

    chunk = pyqtSignal(str)
    done = pyqtSignal()

    def __init__(self, repo: str, prompt: str) -> None:
        super().__init__()
        self.repo = repo
        self.prompt = prompt

    # -- LM Studio (OpenAI-compatible) helpers ------------------------------
    def _model_id(self) -> str:
        try:
            with urllib.request.urlopen(LMSTUDIO_BASE + "/models", timeout=5) as r:
                data = json.loads(r.read().decode())
                return data["data"][0]["id"]
        except Exception:
            return "local-model"

    def _chat(self, messages: list[dict], tools: list[dict], model: str) -> dict:
        payload = json.dumps(
            {"model": model, "messages": messages, "tools": tools, "temperature": 0.2}
        ).encode()
        req = urllib.request.Request(
            LMSTUDIO_BASE + "/chat/completions",
            data=payload,
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=120) as r:
            return json.loads(r.read().decode())

    # -- gate-side validation -----------------------------------------------
    def _git_from_args(self, raw: str) -> Optional[list[str]]:
        """Validate a git argument string; return token list or None if denied."""
        toks = raw.strip().split()
        if not toks:
            return None
        if toks[0] == "git":
            toks = toks[1:]
        if not toks:
            return None
        if toks[0] in DENIED_GIT or toks[0] not in ALLOWED_GIT:
            return None
        joined = " ".join(toks).lower()
        # Never allow lock clearing to sneak through the AI.
        if ".lock" in joined or "rm " in joined or "-delete" in joined:
            return None
        # Deny destructive flags: history rewrite, force, hard reset, file wipes.
        if "--amend" in toks or "--force" in toks or "-f" in toks:
            return None
        if "--hard" in toks or "--force-with-lease" in toks:
            return None
        return toks

    def _tools(self) -> list[dict]:
        return [
            {
                "type": "function",
                "function": {
                    "name": "git",
                    "description": (
                        "Run a git command in the current repository and return its "
                        "output. Provide only the arguments after 'git' (e.g. "
                        "'status -sb', 'log --oneline -n 10', 'checkout main'). "
                        "Only git is available; there is no shell access."
                    ),
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "args": {
                                "type": "string",
                                "description": "git arguments, e.g. 'log --oneline -n 5'",
                            }
                        },
                        "required": ["args"],
                    },
                },
            }
        ]

    def run(self) -> None:  # noqa: D401  (QThread entry point)
        # Reachability checks first, so failures are friendly.
        try:
            model = self._model_id()
        except Exception:
            self.chunk.emit("[AI unavailable] Could not reach LM Studio at "
                            f"{LMSTUDIO_BASE}. Turn the server on (Developer tab).\n")
            self.done.emit()
            return

        try:
            mcp = McpClient(COMMANDER_PY, COMMANDER_ARGS)
        except Exception as exc:
            self.chunk.emit(f"[AI unavailable] Could not start the commander gate: {exc}\n")
            self.done.emit()
            return

        try:
            self._loop(mcp, model)
        except urllib.error.URLError as exc:
            self.chunk.emit(f"[AI error] LM Studio request failed: {exc}\n")
        except Exception as exc:
            self.chunk.emit(f"[AI error] {exc}\n")
        finally:
            mcp.close()
            self.done.emit()

    def _loop(self, mcp: McpClient, model: str) -> None:
        system = (
            "You are a git assistant embedded in a desktop git client. You can "
            "only run git commands via the 'git' tool; you have no shell access. "
            "You may inspect the repo and make safe changes (status, log, diff, "
            "branch, checkout, merge, stash, add, commit, fetch, pull, push). You "
            "CANNOT discard changes, reset, rebase, revert, cherry-pick, amend, "
            "force-push, or clear lock files — those are human-only. Use the tool, "
            "then explain what you did in plain language."
        )
        messages = [
            {"role": "system", "content": system},
            {"role": "user", "content": self.prompt},
        ]
        tools = self._tools()

        for _ in range(8):  # cap tool-call rounds
            resp = self._chat(messages, tools, model)
            msg = resp["choices"][0]["message"]
            messages.append(msg)
            calls = msg.get("tool_calls") or []

            if not calls:
                if msg.get("content"):
                    self.chunk.emit(msg["content"] + "\n")
                return

            for call in calls:
                fn = call.get("function", {})
                try:
                    args = json.loads(fn.get("arguments") or "{}")
                except json.JSONDecodeError:
                    args = {}
                raw = str(args.get("args", ""))
                toks = self._git_from_args(raw)

                if toks is None:
                    result = f"[denied] '{raw}' is not an allowed git command."
                    self.chunk.emit(f"⊘ blocked: git {raw}\n")
                else:
                    self.chunk.emit(f"⚙ git {' '.join(toks)}\n")
                    # Route through the gate's typed tools where possible, else exec.
                    result = self._exec_via_gate(mcp, toks)

                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": call.get("id", ""),
                        "content": result,
                    }
                )

        self.chunk.emit("[stopped] reached the tool-call limit.\n")

    def _exec_via_gate(self, mcp: McpClient, toks: list[str]) -> str:
        """Send a validated git command to commander (the gate runs it)."""
        sub = toks[0]
        cwd = self.repo
        # Prefer the gate's typed read tools for the common inspections.
        try:
            if sub == "status":
                return mcp.call("lc_git_status", {"params": {"cwd": cwd}})
            if sub == "branch" and len(toks) == 1:
                return mcp.call("lc_git_branch", {"params": {"cwd": cwd}})
        except Exception:
            pass  # fall back to generic exec below
        # Everything else: gated command execution. The command must be git; the
        # commander gate independently blocks pipes, metacharacters and any
        # non-whitelisted binary, so this cannot become a raw shell.
        cmd = "git " + " ".join(toks)
        return mcp.call("lc_exec_command", {"params": {"command": cmd, "cwd": cwd}})


class AiPane(QWidget):
    def __init__(self, repo: str) -> None:
        super().__init__()
        self.repo = repo
        self.worker: Optional[AiWorker] = None

        self.view = QTextEdit(readOnly=True)
        self.view.setFont(QFont("monospace", 9))
        self.view.setPlaceholderText(
            "Ask about the repo in plain language. The assistant may only run "
            "git commands, through the commander gate. It cannot clear locks."
        )
        self.input = QLineEdit()
        self.input.setPlaceholderText("Ask the git assistant…")
        self.input.returnPressed.connect(self._ask)
        self.btn = QPushButton("Ask")
        self.btn.clicked.connect(self._ask)

        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        row.addWidget(self.input, 1)
        row.addWidget(self.btn)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(4, 4, 4, 4)
        lay.addWidget(self.view, 1)
        lay.addLayout(row)

    def set_repo(self, repo: str) -> None:
        self.repo = repo

    def _append(self, text: str) -> None:
        self.view.moveCursor(self.view.textCursor().MoveOperation.End)
        self.view.insertPlainText(text)
        self.view.moveCursor(self.view.textCursor().MoveOperation.End)

    def _ask(self) -> None:
        prompt = self.input.text().strip()
        if not prompt or (self.worker and self.worker.isRunning()):
            return
        self.input.clear()
        self._append(f"\n› {prompt}\n")
        self.btn.setEnabled(False)
        self.worker = AiWorker(self.repo, prompt)
        self.worker.chunk.connect(self._append)
        self.worker.done.connect(self._finish)
        self.worker.start()

    def _finish(self) -> None:
        self.btn.setEnabled(True)


# --------------------------------------------------------------------------- #
# Clear locks — button-only, guarded                                          #
# --------------------------------------------------------------------------- #

def find_lock_files(repo: str) -> list[str]:
    git_dir = os.path.join(repo, ".git")
    if not os.path.isdir(git_dir):
        return []
    out = []
    for root, _dirs, files in os.walk(git_dir):
        for f in files:
            if f.endswith(".lock"):
                out.append(os.path.join(root, f))
    return out


def git_process_touching(repo: str) -> Optional[str]:
    """
    Return a description of any *other* git process operating on this repo, or
    None if the coast is clear. Scans /proc; best-effort, Linux-only.
    """
    real = os.path.realpath(repo)
    try:
        pids = [d for d in os.listdir("/proc") if d.isdigit()]
    except OSError:
        return None
    me = os.getpid()
    for pid in pids:
        if int(pid) == me:
            continue
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as fh:
                argv = fh.read().split(b"\x00")
            argv = [a.decode(errors="replace") for a in argv if a]
            if not argv:
                continue
            exe = os.path.basename(argv[0])
            if exe != "git":
                continue
            cwd = os.path.realpath(f"/proc/{pid}/cwd")
            if cwd == real or cwd.startswith(real + os.sep) or real in " ".join(argv):
                return f"pid {pid}: {' '.join(argv[:6])}"
        except (OSError, PermissionError):
            continue
    return None


# --------------------------------------------------------------------------- #
# Main window                                                                 #
# --------------------------------------------------------------------------- #

class MainWindow(QMainWindow):
    def __init__(self, repo: str) -> None:
        super().__init__()
        self.repo = repo
        self.setWindowTitle(f"Gitlam — {repo}")
        self.resize(1200, 780)

        # Commit rows the user has expanded (keys: sha / WORKDIR).
        self.expanded: set[str] = set()

        # Panes -------------------------------------------------------------
        self.graph = GraphView()
        self.graph.commitSelected.connect(self._on_select)
        self.graph.fileClicked.connect(self._on_file_clicked)
        self.graph.toggleExpand.connect(self._on_toggle_expand)
        self.graph.toggleStage.connect(self._on_toggle_stage)
        self.graph.contextRequested.connect(self._on_context)
        graph_scroll = QScrollArea()
        graph_scroll.setWidgetResizable(True)
        graph_scroll.setWidget(self.graph)

        self.detail = DetailPane(repo)
        self.terminal = GitTerminal(repo)
        self.terminal.ran.connect(self.refresh)
        self.ai = AiPane(repo)
        self.commit_panel = CommitPanel()
        self.commit_panel.commitRequested.connect(self._do_commit)
        self.commit_panel.stageAllRequested.connect(self._stage_all)
        self.commit_panel.unstageAllRequested.connect(self._unstage_all)

        top = QSplitter(Qt.Orientation.Horizontal)
        top.addWidget(graph_scroll)
        right = QSplitter(Qt.Orientation.Vertical)
        right.addWidget(self.detail)
        right.addWidget(self.commit_panel)
        right.setSizes([460, 240])
        top.addWidget(right)
        top.setSizes([820, 380])

        # Bottom band spans the full width: git terminal on the left, the AI
        # assistant on the right, so the assistant has real room to work.
        bottom = QSplitter(Qt.Orientation.Horizontal)
        bottom.addWidget(self.terminal)
        bottom.addWidget(self.ai)
        bottom.setSizes([620, 580])

        outer = QSplitter(Qt.Orientation.Vertical)
        outer.addWidget(top)
        outer.addWidget(bottom)
        outer.setSizes([520, 260])

        # 6px grab zone per handle; the visible 1px line is drawn by the app
        # stylesheet (SPLITTER_QSS) centred inside that width.
        for sp in (top, right, bottom, outer):
            sp.setHandleWidth(6)

        self.setCentralWidget(outer)

        # Toolbar for streamed actions -------------------------------------
        self.action_runner = GitProcess(repo)
        self.action_runner.output.connect(self.terminal._append)
        self.action_runner.finished.connect(lambda _c: self.refresh())

        self._build_toolbar()
        self.refresh()

    # -- toolbar ------------------------------------------------------------
    def _build_toolbar(self) -> None:
        tb = QToolBar("Actions")
        tb.setMovable(False)
        self.addToolBar(tb)

        def add(label: str, slot) -> None:
            act = QAction(label, self)
            act.triggered.connect(slot)
            tb.addAction(act)

        add("Refresh", self.refresh)
        tb.addSeparator()
        add("Fetch", lambda: self._action(["fetch", "--all", "--prune"]))
        add("Pull", lambda: self._action(["pull"]))
        add("Push", lambda: self._action(["push"]))
        tb.addSeparator()
        add("Commit", self._commit)
        add("Branch", self._branch)
        add("Checkout", self._checkout)
        add("Merge", self._merge)
        tb.addSeparator()
        add("Stash", lambda: self._action(["stash"]))
        add("Pop", lambda: self._action(["stash", "pop"]))
        add("Undo", self._undo)
        add("Redo", self._redo)
        tb.addSeparator()
        add("Open Repo…", self._open_repo)

        # Clear locks lives apart, visually, to signal it is special.
        tb.addSeparator()
        lock_btn = QPushButton("\U0001f513 Clear locks")
        lock_btn.setToolTip("Delete stale *.lock files in .git (guarded, human-only)")
        lock_btn.clicked.connect(self._clear_locks)
        tb.addWidget(lock_btn)

    # -- action plumbing ----------------------------------------------------
    def _action(self, args: list[str]) -> None:
        if self.action_runner.busy():
            self._toast("A git command is still running.")
            return
        self.action_runner.run(args)

    def _commit(self) -> None:
        # Toolbar "Commit" focuses the composer rather than a one-line dialog.
        self.commit_panel.msg.setFocus()

    def _do_commit(self, subject: str, body: str) -> None:
        subject = subject.strip()
        if not subject:
            self._toast("Enter a commit summary on the first line.")
            return
        # Commit only what is staged — the tree checkboxes are the source of truth.
        if not any(f["staged"] for f in workdir_files(self.repo)):
            self._toast("Nothing is staged. Tick files in the tree (or use "
                        "'Stage all') before committing.")
            return
        args = ["commit", "-m", subject]
        if body:
            args += ["-m", body]
        code, out = run_git(self.repo, args)
        self.terminal._append("$ git " + " ".join(args) + "\n" + out + "\n")
        if code == 0:
            self.commit_panel.clear_message()
        self.refresh()

    def _stage_all(self) -> None:
        run_git(self.repo, ["add", "-A"])
        self.terminal._append("$ git add -A\n")
        self.refresh()

    def _unstage_all(self) -> None:
        run_git(self.repo, ["reset", "-q"])
        self.terminal._append("$ git reset\n")
        self.refresh()

    def _branch(self) -> None:
        name, ok = QInputDialog.getText(self, "New branch", "Branch name:")
        if ok and name.strip():
            self._action(["checkout", "-b", name.strip()])

    def _checkout(self) -> None:
        target, ok = QInputDialog.getText(
            self, "Checkout", "Branch / commit to check out:"
        )
        if ok and target.strip():
            self._action(["checkout", target.strip()])

    def _merge(self) -> None:
        branch, ok = QInputDialog.getText(self, "Merge", "Branch to merge in:")
        if ok and branch.strip():
            self._action(["merge", branch.strip()])

    def _undo(self) -> None:
        if self._confirm(
            "Undo",
            "Move HEAD back one step (git reset --soft HEAD~1)?\n"
            "Your working changes are kept; the last commit is un-committed.",
        ):
            self._action(["reset", "--soft", "HEAD~1"])

    def _redo(self) -> None:
        if self._confirm(
            "Redo",
            "Re-apply the previously undone position (git reset --soft "
            "HEAD@{1})?\nThis uses the reflog to step forward.",
        ):
            self._action(["reset", "--soft", "HEAD@{1}"])

    def _open_repo(self) -> None:
        path = QFileDialog.getExistingDirectory(self, "Open repository", self.repo)
        if not path:
            return
        if not is_git_repo(path):
            self._toast("That folder is not a git repository.")
            return
        self.repo = path
        self.setWindowTitle(f"Gitlam — {path}")
        self.detail.set_repo(path)
        self.terminal.set_repo(path)
        self.ai.set_repo(path)
        self.action_runner.repo = path
        self.refresh()

    # -- clear locks (guarded, button-only) ---------------------------------
    def _clear_locks(self) -> None:
        busy = self.action_runner.busy() or self.terminal.runner.busy()
        if busy:
            self._toast("Gitlam is running a git command right now. Wait for it "
                        "to finish before clearing locks.")
            return

        other = git_process_touching(self.repo)
        if other:
            QMessageBox.warning(
                self,
                "A git process is active",
                "Refusing to clear locks: another git process appears to be "
                f"using this repo.\n\n{other}\n\nClose it first, then try again.",
            )
            return

        locks = find_lock_files(self.repo)
        if not locks:
            self._toast("No .lock files found in .git.")
            return

        listing = "\n".join("  " + os.path.relpath(l, self.repo) for l in locks)
        ok = QMessageBox.question(
            self,
            "Clear locks",
            "No git process seems to be running. Delete these lock files?\n\n"
            f"{listing}\n\nOnly do this if you are sure nothing legitimate is "
            "mid-operation.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if ok != QMessageBox.StandardButton.Yes:
            return

        removed, failed = [], []
        for l in locks:
            try:
                os.remove(l)
                removed.append(l)
            except OSError as exc:
                failed.append(f"{l}: {exc}")
        self.terminal._append(
            "[clear locks] removed:\n"
            + "".join("  " + os.path.relpath(r, self.repo) + "\n" for r in removed)
            + ("".join("  FAILED " + f + "\n" for f in failed) if failed else "")
        )
        self.refresh()

    # -- refresh / selection ------------------------------------------------
    def refresh(self) -> None:
        commits = load_commits(self.repo)
        wip = workdir_node(self.repo)
        if wip is not None:
            commits = [wip] + commits  # WIP node sits above HEAD
        rows = layout_graph(commits)

        items: list = []
        for row in rows:
            key = row.commit.sha
            row.expanded = key in self.expanded
            items.append(row)
            if not row.expanded:
                continue
            if key == WORKDIR:
                for f in workdir_files(self.repo):
                    items.append(FileRow(
                        "workdir_file", WORKDIR, row.col, f["status"],
                        f["path"], f["staged"], f["untracked"],
                    ))
            else:
                for status, path in commit_files(self.repo, key):
                    items.append(FileRow(
                        "commit_file", key, row.col, status, path, None,
                    ))
        self.graph.set_items(items)

        _c, status = run_git(self.repo, ["status", "-sb"])
        head = status.splitlines()[0] if status else ""
        self.setWindowTitle(f"Gitlam — {self.repo}   [{head}]")

    def _on_select(self, sha: str) -> None:
        if sha == WORKDIR:
            self.detail.show_workdir()
        else:
            self.detail.show_commit(sha)

    def _on_file_clicked(self, fr: FileRow) -> None:
        self.detail.show_file_diff(fr)

    def _on_toggle_expand(self, key: str) -> None:
        if key in self.expanded:
            self.expanded.discard(key)
        else:
            self.expanded.add(key)
        self.refresh()

    def _on_toggle_stage(self, path: str) -> None:
        # Determine current staged state from porcelain, then flip it.
        staged = any(
            f["path"] == path and f["staged"] for f in workdir_files(self.repo)
        )
        if staged:
            run_git(self.repo, ["reset", "-q", "HEAD", "--", path])
        else:
            run_git(self.repo, ["add", "--", path])
        self.refresh()

    # -- right-click context menus ------------------------------------------
    def _on_context(self, item, global_pos) -> None:
        """
        Build a context menu for the clicked tree item. Entries are declared as
        (label, callable, destructive) tuples so new verbs (reset/rebase/revert/
        amend/cherry-pick, later) are a one-line addition. Destructive entries
        confirm before acting and are never exposed to the AI.
        """
        menu = QMenu(self)
        entries: list = []

        if isinstance(item, Row):
            sha = item.commit.sha
            if sha == WORKDIR:
                entries = [
                    ("Commit", lambda: self.commit_panel.msg.setFocus(), False),
                    ("Stage all", self._stage_all, False),
                    ("Unstage all", self._unstage_all, False),
                    (None, None, False),
                    ("Discard changes", self._discard_all, True),
                ]
            else:
                entries = [
                    ("Copy SHA", lambda: self._copy(sha), False),
                    ("Copy message", lambda: self._copy_message(sha), False),
                    ("View diff", lambda: self.detail.show_commit(sha), False),
                ]
        elif isinstance(item, FileRow):
            if item.kind == "workdir_file":
                toggle = "Unstage" if item.staged else "Stage"
                # Untracked files can only be "discarded" by removal — label it
                # honestly and send it to Trash, not a hard delete.
                discard_label = (
                    "Delete untracked file (to Trash)…" if item.untracked
                    else "Discard changes…"
                )
                entries = [
                    (toggle, lambda: self._on_toggle_stage(item.path), False),
                    (discard_label, lambda: self._discard_file(item), True),
                    ("Open", lambda: self._open_file(item.path), False),
                    ("Copy path", lambda: self._copy(item.path), False),
                ]
            else:
                entries = [
                    ("View diff", lambda: self._on_file_clicked(item), False),
                    ("Copy path", lambda: self._copy(item.path), False),
                ]

        for label, slot, destructive in entries:
            if label is None:
                menu.addSeparator()
                continue
            act = menu.addAction(label)
            if destructive:
                act.setIcon(self.style().standardIcon(
                    self.style().StandardPixmap.SP_MessageBoxWarning))
            act.triggered.connect(slot)
        if not menu.isEmpty():
            menu.exec(global_pos)

    def _copy(self, text: str) -> None:
        QApplication.clipboard().setText(text)

    def _copy_message(self, sha: str) -> None:
        _c, out = run_git(self.repo, ["show", "-s", "--format=%B", sha])
        self._copy(out.strip())

    def _open_file(self, path: str) -> None:
        target = os.path.join(self.repo, path)
        try:
            subprocess.Popen(["xdg-open", target])
        except Exception as exc:
            self._toast(f"Could not open the file: {exc}")

    def _trash(self, abs_path: str) -> bool:
        """Move a file to the desktop Trash (recoverable). True on success."""
        try:
            r = subprocess.run(
                ["gio", "trash", abs_path],
                capture_output=True, text=True, timeout=15,
            )
            return r.returncode == 0
        except Exception:
            return False

    def _discard_file(self, fr: FileRow) -> None:
        if fr.untracked:
            # Untracked: the file only exists on disk, so discarding = removing
            # it. Send it to Trash so it is recoverable, and be explicit.
            if not self._confirm(
                "Delete untracked file",
                f"'{fr.path}' is a new, untracked file — it has never been "
                "committed. Discarding it removes it from disk.\n\nIt will be "
                "moved to Trash (recoverable). Continue?",
            ):
                return
            abs_path = os.path.join(self.repo, fr.path)
            if self._trash(abs_path):
                self.terminal._append(f"[discard] moved to Trash: {fr.path}\n")
            elif self._confirm(
                "Trash unavailable",
                "Could not move the file to Trash. Permanently delete "
                f"'{fr.path}' from disk instead? This cannot be undone.",
            ):
                try:
                    os.remove(abs_path)
                    self.terminal._append(f"[discard] deleted: {fr.path}\n")
                except OSError as exc:
                    self._toast(f"Could not delete the file: {exc}")
                    return
            else:
                return
        else:
            # Tracked: revert edits back to HEAD. The file is kept on disk.
            if not self._confirm(
                "Discard changes",
                f"Revert all changes to:\n\n  {fr.path}\n\nThe file is kept; "
                "your edits since the last commit are lost. Continue?",
            ):
                return
            run_git(self.repo, ["restore", "--staged", "--worktree", "--", fr.path])
            self.terminal._append(f"[discard] reverted: {fr.path}\n")
        self.refresh()

    def _discard_all(self) -> None:
        if not self._confirm(
            "Discard changes",
            "Discard ALL tracked changes in the working tree "
            "(git restore --staged --worktree .)?\n\nUntracked files are left "
            "alone — discard those individually. This cannot be undone.",
        ):
            return
        run_git(self.repo, ["restore", "--staged", "--worktree", "--", "."])
        self.terminal._append("[discard] tracked working-tree changes restored\n")
        self.refresh()

    # -- small helpers ------------------------------------------------------
    def _confirm(self, title: str, text: str) -> bool:
        return (
            QMessageBox.question(
                self,
                title,
                text,
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            == QMessageBox.StandardButton.Yes
        )

    def _toast(self, text: str) -> None:
        QMessageBox.information(self, "Gitlam", text)


# --------------------------------------------------------------------------- #
# Entry point                                                                 #
# --------------------------------------------------------------------------- #

def resolve_repo(argv: list[str]) -> Optional[str]:
    if len(argv) > 1 and is_git_repo(argv[1]):
        return os.path.realpath(argv[1])
    if is_git_repo(os.getcwd()):
        return os.path.realpath(os.getcwd())
    here = os.path.dirname(os.path.realpath(__file__))
    if is_git_repo(here):
        return here
    return None


# Pane separators: each splitter handle is 6px wide (comfortable to grab) with a
# 1px line centred inside it. Margins carve a 1px strip out of the 6px handle;
# the rest of the handle stays transparent. One place, hardcoded — not a theme.
SPLITTER_QSS = (
    "QSplitter::handle { background-color: transparent; }"
    "QSplitter::handle:horizontal { margin: 0px 2px 0px 3px;"
    " background-color: #4a4a4a; }"
    "QSplitter::handle:vertical { margin: 2px 0px 3px 0px;"
    " background-color: #4a4a4a; }"
)


def main() -> None:
    app = QApplication(sys.argv)
    app.setStyle("Fusion")
    app.setStyleSheet(SPLITTER_QSS)

    repo = resolve_repo(sys.argv)
    if repo is None:
        repo = QFileDialog.getExistingDirectory(None, "Open a git repository")
        if not repo or not is_git_repo(repo):
            QMessageBox.critical(None, "Gitlam", "No git repository selected.")
            return
        repo = os.path.realpath(repo)

    win = MainWindow(repo)
    win.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
