#!/usr/bin/env python3
# SPDX-License-Identifier: PolyForm-Shield-1.0.0
# Copyright (c) 2026 James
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
Optional. Issues git commands through the Lamsystems-commander MCP server and a
local OpenAI-compatible model server. Every command is checked by that gate
before it runs; there is no path to a raw shell around it. The pane stays off
until `commander_python` is set (see README, Configuration). The AI is constrained to git verbs, and lock
clearing is excluded by construction (it is not a git command, and the gate
blocks `rm`/`find -delete` anyway).

Run:  python3 gitlam.py [/path/to/repo]
Deps: PyQt6  (pip install --user PyQt6)
"""

from __future__ import annotations

import datetime
import json
import os
import subprocess
import sys
import urllib.request
import urllib.error
from dataclasses import dataclass, field
from typing import Optional

from PyQt6.QtCore import (
    QEvent, QObject, QPointF, QProcess, QRectF, QSettings, QSize, Qt, QThread,
    pyqtSignal,
)
from PyQt6.QtGui import (
    QAction,
    QColor,
    QFont,
    QFontDatabase,
    QFontMetrics,
    QIcon,
    QKeySequence,
    QPainter,
    QPainterPath,
    QPen,
    QBrush,
    QSyntaxHighlighter,
    QTextCharFormat,
)
from PyQt6.QtWidgets import (
    QApplication,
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
    QSizePolicy,
    QSplitter,
    QTabBar,
    QTextEdit,
    QToolBar,
    QVBoxLayout,
    QWidget,
)

# --------------------------------------------------------------------------- #
# Configuration                                                               #
# --------------------------------------------------------------------------- #

def _user_setting(key: str, default: str = "") -> str:
    """A per-user setting from ~/.config/LamSystems/Gitlam.conf (see README)."""
    value = QSettings("LamSystems", "Gitlam").value(key, default)
    return str(value or default).strip()


# The Lamsystems-commander MCP server (the AI gate), launched with the python
# from its own venv so its dependencies resolve. Empty by default: the AI pane
# stays off until `commander_python` is set in the settings file.
COMMANDER_PY = _user_setting("commander_python")
COMMANDER_ARGS = ["-m", _user_setting("commander_module", "lamsystems_commander")]

# The local OpenAI-compatible model server (LM Studio's default address).
LMSTUDIO_BASE = "http://localhost:1234/v1"

# Files copied into a freshly initialised repo by "Init Repo…". Read-only:
# Gitlam never writes into this folder. Empty by default: init still works,
# just without a template, until `repo_template_dir` is set in the settings file.
REPO_TEMPLATE_DIR = _user_setting("repo_template_dir")

# Visual constants for the commit graph.
ROW_H = 28          # pixels per commit row (minimum; grows with the UI font)
SHA_W = 64          # short-sha column width
COL_W = 16          # horizontal spacing between graph lanes
DOT_R = 5           # commit node radius
GRAPH_PAD = 12      # left padding before the first lane
DATE_W = 130        # right-hand date column width

# A small, stable palette for graph lanes.
LANE_COLORS = [
    "#4aa3ff", "#00c48c", "#ff8f3f", "#c678dd",
    "#e5c07b", "#e06c75", "#56b6c2", "#98c379",
]


def ui_font() -> QFont:
    """The desktop's general UI font, at the user's size."""
    return QFontDatabase.systemFont(QFontDatabase.SystemFont.GeneralFont)


def mono_font() -> QFont:
    """The desktop's fixed-width font (diffs, terminal, assistant)."""
    return QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont)


def pane_title(text: str) -> QLabel:
    """A thin, muted caption strip that names a pane."""
    lab = QLabel(text.upper())
    f = ui_font()
    f.setPointSizeF(max(7.0, f.pointSizeF() - 1.5))
    f.setBold(True)
    f.setLetterSpacing(QFont.SpacingType.PercentageSpacing, 108)
    lab.setFont(f)
    pal = lab.palette()
    pal.setColor(pal.ColorRole.WindowText,
                 pal.color(pal.ColorRole.PlaceholderText))
    lab.setPalette(pal)
    lab.setContentsMargins(2, 2, 2, 2)
    # Never let a caption dictate its pane's minimum width — a long caption
    # would otherwise stop the splitter shrinking the pane and squeeze out its
    # neighbour. Long text is simply clipped.
    lab.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
    lab.setMinimumWidth(0)
    return lab


def lane_color(idx: int) -> QColor:
    """Colour for a lane by its colour index (assigned when the lane opens)."""
    return QColor(LANE_COLORS[idx % len(LANE_COLORS)])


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
    """
    A laid-out commit row: node column plus snapshots of the active lanes just
    above and just below the node. Each lane carries the sha it is waiting to
    draw next and a colour index that stays with the lane for its whole life,
    so a branch keeps one colour from tip to root.
    """
    commit: Commit
    col: int
    color: int = 0                                           # node colour idx
    lanes_before: list[Optional[str]] = field(default_factory=list)
    lanes_after: list[Optional[str]] = field(default_factory=list)
    colors_after: list[int] = field(default_factory=list)   # parallel to lanes_after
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


def git_init(path: str) -> tuple[int, str]:
    """Run `git init` in `path` (which need not be a repo yet)."""
    return run_git(path, ["init"])


def template_substitutions(project: str, folder: str) -> dict[str, str]:
    """The placeholders Init Repo fills. Everything else is left for later."""
    return {
        "<PROJECT NAME>": project,
        "<REPO FOLDER NAME>": folder,
        "<YYYY-MM-DD>": datetime.date.today().isoformat(),
    }


def apply_repo_template(repo: str, project: str) -> tuple[list[str], list[str], bool]:
    """
    Copy every file in REPO_TEMPLATE_DIR into the repo root, filling the init
    placeholders. Returns (written, skipped, template_found). A file that
    already exists in the target is skipped, never overwritten.
    """
    if not REPO_TEMPLATE_DIR or not os.path.isdir(REPO_TEMPLATE_DIR):
        return [], [], False
    subs = template_substitutions(project, os.path.basename(repo.rstrip("/")))
    written: list[str] = []
    skipped: list[str] = []
    for name in sorted(os.listdir(REPO_TEMPLATE_DIR)):
        src = os.path.join(REPO_TEMPLATE_DIR, name)
        if not os.path.isfile(src):
            continue
        dst = os.path.join(repo, name)
        if os.path.exists(dst):
            skipped.append(name)
            continue
        with open(src, encoding="utf-8") as fh:
            text = fh.read()
        for key, val in subs.items():
            text = text.replace(key, val)
        with open(dst, "w", encoding="utf-8") as fh:
            fh.write(text)
        written.append(name)
    return written, skipped, True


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
    Assign each commit a lane (column) and snapshot the active lanes around it.

    Classic lane-assignment: walk the commits top-to-bottom (newest first),
    keeping a list of "active lanes" where each entry holds the sha the lane is
    waiting to draw next. When we reach that commit it takes the lane; the lane
    is then handed to the commit's first parent, and extra parents (merges) open
    new lanes. Every lane also carries a colour index, assigned once when the
    lane opens and inherited by the first parent, so a branch is one colour.
    Drawing later compares consecutive rows' snapshots to connect the dots.
    """
    lanes: list[Optional[str]] = []
    colors: list[int] = []
    next_color = 0
    rows: list[Row] = []

    def open_lane(sha: str) -> int:
        nonlocal next_color
        if None in lanes:
            j = lanes.index(None)
        else:
            j = len(lanes)
            lanes.append(None)
            colors.append(0)
        lanes[j] = sha
        colors[j] = next_color
        next_color += 1
        return j

    for c in commits:
        # Find (or open) this commit's column.
        if c.sha in lanes:
            col = lanes.index(c.sha)
        else:
            col = open_lane(c.sha)
        color = colors[col]

        # Any other lane also waiting on this sha merges into `col`.
        for j in range(len(lanes)):
            if j != col and lanes[j] == c.sha:
                lanes[j] = None
        before = list(lanes)

        # Hand the lane to the first parent; open lanes for extra parents.
        if c.parents:
            lanes[col] = c.parents[0]
            for p in c.parents[1:]:
                if p not in lanes:
                    open_lane(p)
        else:
            lanes[col] = None

        while lanes and lanes[-1] is None:
            lanes.pop()
            colors.pop()

        rows.append(Row(
            commit=c, col=col, color=color,
            lanes_before=before, lanes_after=list(lanes),
            colors_after=list(colors),
        ))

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
    commitActivated = pyqtSignal(str)        # double-click on a commit row

    def __init__(self) -> None:
        super().__init__()
        self.items: list = []                 # Row | FileRow
        self.selected = -1
        self.hover = -1
        self.head_sha: Optional[str] = None
        self.setMouseTracking(True)
        self.setFont(ui_font())
        self._mono = mono_font()
        self._mono.setPointSize(self.font().pointSize())
        self.row_h = max(ROW_H, QFontMetrics(self.font()).height() + 12)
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
        self.setMinimumHeight(len(items) * self.row_h + 8)
        self.updateGeometry()
        self.update()

    # -- geometry -----------------------------------------------------------
    def _graph_px(self) -> int:
        return GRAPH_PAD + (self._max_lanes + 1) * COL_W

    def _lane_x(self, col: int) -> float:
        return GRAPH_PAD + col * COL_W + COL_W / 2

    def _row_y(self, i: int) -> float:
        return i * self.row_h + self.row_h / 2

    def _triangle_rect(self, i: int) -> QRectF:
        return QRectF(self._graph_px() + 2, i * self.row_h + 8, 12, 12)

    def _checkbox_rect(self, i: int) -> QRectF:
        # file rows are indented; the checkbox sits at the indent.
        return QRectF(self._graph_px() + 20, i * self.row_h + 8, 13, 13)

    # -- interaction --------------------------------------------------------
    def mousePressEvent(self, e) -> None:  # noqa: N802
        i = int(e.position().y() // self.row_h)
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

    def mouseDoubleClickEvent(self, e) -> None:  # noqa: N802
        i = int(e.position().y() // self.row_h)
        if 0 <= i < len(self.items) and isinstance(self.items[i], Row):
            self.commitActivated.emit(self.items[i].commit.sha)

    def mouseMoveEvent(self, e) -> None:  # noqa: N802
        i = int(e.position().y() // self.row_h)
        i = i if 0 <= i < len(self.items) else -1
        if i != self.hover:
            self.hover = i
            self.update()

    def leaveEvent(self, _e) -> None:  # noqa: N802
        if self.hover != -1:
            self.hover = -1
            self.update()

    def contextMenuEvent(self, e) -> None:  # noqa: N802
        # QContextMenuEvent exposes pos()/globalPos() (not position()).
        i = int(e.pos().y() // self.row_h)
        if 0 <= i < len(self.items):
            self.selected = i
            self.update()
            self.contextRequested.emit(self.items[i], e.globalPos())

    # -- painting -----------------------------------------------------------
    # -- colours ------------------------------------------------------------
    # Everything that is "just text on a background" comes from the widget's
    # palette so the graph matches the panes beside it on any KDE colour scheme.
    # Only semantic colours (lanes, file status, HEAD/tag chips) are fixed.
    def _pal(self) -> dict:
        pal = self.palette()
        base = pal.color(pal.ColorRole.Base)
        text = pal.color(pal.ColorRole.Text)
        hl = pal.color(pal.ColorRole.Highlight)
        muted = QColor(text)
        muted.setAlphaF(0.55)
        faint = QColor(text)
        faint.setAlphaF(0.18)
        sel = QColor(hl)
        sel.setAlphaF(0.22)
        chip = QColor(text)
        chip.setAlphaF(0.12)
        hover = QColor(text)
        hover.setAlphaF(0.06)
        return {
            "base": base, "text": text, "muted": muted, "faint": faint,
            "sel": sel, "chip": chip, "hover": hover, "accent": hl,
            "accent_text": pal.color(pal.ColorRole.HighlightedText),
        }

    def paintEvent(self, _e) -> None:  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        fm = QFontMetrics(self.font())
        w = self.width()
        pal = self._pal()
        p.fillRect(self.rect(), pal["base"])

        if 0 <= self.hover < len(self.items) and self.hover != self.selected:
            p.fillRect(0, self.hover * self.row_h, w, self.row_h, pal["hover"])
        if 0 <= self.selected < len(self.items):
            p.fillRect(0, self.selected * self.row_h, w, self.row_h, pal["sel"])

        # Map each commit row to its item index, then draw edges between
        # consecutive commit rows (spanning any file rows between them).
        commit_idx = [i for i, it in enumerate(self.items) if isinstance(it, Row)]
        for a, b in zip(commit_idx, commit_idx[1:]):
            ra, rb = self.items[a], self.items[b]
            y0, y1 = self._row_y(a), self._row_y(b)
            node_x = self._lane_x(ra.col)
            for j, sha in enumerate(ra.lanes_after):
                if sha is None:
                    continue
                if rb.commit.sha == sha:
                    tcol = rb.col
                elif sha in rb.lanes_after:
                    tcol = rb.lanes_after.index(sha)
                else:
                    continue
                x1 = self._lane_x(tcol)
                color = ra.colors_after[j]
                # A lane that was already running above this row passes
                # straight through; a lane that this node hands to one of its
                # parents (first parent in `col`, extra parents on a merge)
                # starts at the node itself.
                passes = (
                    j != ra.col
                    and j < len(ra.lanes_before)
                    and ra.lanes_before[j] == sha
                )
                if passes:
                    self._draw_edge(p, self._lane_x(j), y0, x1, y1, color)
                if sha in ra.commit.parents:
                    self._draw_edge(p, node_x, y0, x1, y1, color)

        for i, item in enumerate(self.items):
            if isinstance(item, Row):
                self._paint_commit(p, fm, w, i, item, pal)
            else:
                self._paint_file(p, fm, w, i, item, pal)

        p.end()

    def _paint_commit(self, p, fm, w, i, row: Row, pal: dict) -> None:
        x = self._lane_x(row.col)
        y = self._row_y(i)
        if row.commit.sha == WORKDIR:
            p.setPen(QPen(QColor("#e5c07b"), 2, Qt.PenStyle.DashLine))
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.drawEllipse(QPointF(x, y), DOT_R + 1, DOT_R + 1)
        else:
            col = lane_color(row.color)
            p.setPen(QPen(col.darker(130), 2))
            p.setBrush(QBrush(col))
            p.drawEllipse(QPointF(x, y), DOT_R, DOT_R)

        # disclosure triangle
        tri = self._triangle_rect(i)
        p.setPen(pal["muted"])
        p.setBrush(pal["muted"])
        cx, cy = tri.center().x(), tri.center().y()
        if row.expanded:
            pts = [QPointF(cx - 4, cy - 2), QPointF(cx + 4, cy - 2), QPointF(cx, cy + 4)]
        else:
            pts = [QPointF(cx - 2, cy - 4), QPointF(cx - 2, cy + 4), QPointF(cx + 4, cy)]
        p.drawPolygon(*pts)

        y_top = i * self.row_h
        baseline = y_top + (self.row_h + fm.ascent() - fm.descent()) // 2
        xt = self._graph_px() + 20

        c = row.commit
        is_head = c.sha == self.head_sha

        # short sha in a fixed, muted, monospace column
        if c.sha != WORKDIR:
            p.save()
            p.setFont(self._mono)
            p.setPen(pal["muted"])
            p.drawText(int(xt), int(baseline), c.sha[:7])
            p.restore()
        xt += SHA_W

        for ref in c.refs:
            chip = self._chip_text(ref)
            cw = fm.horizontalAdvance(chip) + 12
            rect = QRectF(xt, y_top + 5, cw, self.row_h - 10)
            bg, fg = pal["chip"], pal["text"]
            if "HEAD" in ref:
                bg, fg = pal["accent"], pal["accent_text"]
            elif ref.startswith("tag:"):
                bg, fg = QColor("#6b5b3f"), QColor("#e5e9f0")
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(bg)
            p.drawRoundedRect(rect, 4, 4)
            p.setPen(fg)
            p.drawText(rect, Qt.AlignmentFlag.AlignCenter, chip)
            xt += cw + 5

        avail = w - DATE_W - 12 - xt
        subject = c.subject
        if avail > 20:
            subject = fm.elidedText(subject, Qt.TextElideMode.ElideRight, int(avail))
        p.setPen(QColor("#e5c07b") if c.sha == WORKDIR else pal["text"])
        if is_head:
            p.save()
            f = QFont(self.font())
            f.setBold(True)
            p.setFont(f)
            p.drawText(int(xt), int(baseline), subject)
            p.restore()
        else:
            p.drawText(int(xt), int(baseline), subject)

        p.setPen(pal["muted"])
        date_rect = QRectF(w - DATE_W - 8, y_top, DATE_W, self.row_h)
        p.drawText(
            date_rect,
            int(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter),
            c.date,
        )

    _STATUS_COLORS = {
        "A": "#98c379", "M": "#e5c07b", "D": "#e06c75",
        "R": "#56b6c2",
    }

    def _paint_file(self, p, fm, w, i, fr: FileRow, pal: dict) -> None:
        # faint guide line continuing the parent's lane through this row
        lx = self._lane_x(fr.col)
        p.setPen(QPen(pal["faint"], 2))
        p.drawLine(QPointF(lx, i * self.row_h), QPointF(lx, i * self.row_h + self.row_h))

        y_top = i * self.row_h
        baseline = y_top + (self.row_h + fm.ascent() - fm.descent()) // 2
        x = self._graph_px() + 20

        if fr.kind == "workdir_file":
            box = self._checkbox_rect(i)
            p.setPen(QPen(pal["muted"], 1))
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
        st = self._STATUS_COLORS.get(fr.status)
        p.save()
        p.setFont(self._mono)
        p.setPen(QColor(st) if st else pal["muted"])
        p.drawText(int(x), int(baseline), fr.status)
        p.restore()
        x += 16

        avail = w - 12 - x
        path = fr.path
        if avail > 20:
            path = fm.elidedText(path, Qt.TextElideMode.ElideLeft, int(avail))
        p.setPen(pal["text"])
        p.drawText(int(x), int(baseline), path)

    def _draw_edge(self, p, x0, y0, x1, y1, color: int) -> None:
        p.setPen(QPen(lane_color(color), 2))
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

class GitProcess(QObject):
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
        self.view.setFont(mono_font())
        self.input = QLineEdit()
        self.input.setPlaceholderText("git status, git log --oneline, …  (git only)")
        self.input.returnPressed.connect(self._submit)

        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        row.addWidget(QLabel("git ›"))
        row.addWidget(self.input, 1)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(8, 6, 8, 8)
        lay.setSpacing(4)
        lay.addWidget(pane_title("Git terminal"))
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


class DetailPane(QWidget):
    """
    Commit / file detail: a header block (what is selected, who, when, sha)
    in the UI font, over a monospace body holding the file list or diff.
    """

    def __init__(self, repo: str) -> None:
        super().__init__()
        self.repo = repo

        self.header = QLabel()
        self.header.setFont(ui_font())
        self.header.setTextFormat(Qt.TextFormat.RichText)
        self.header.setWordWrap(True)
        self.header.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
        )
        self.header.setContentsMargins(8, 6, 8, 6)
        self.header.hide()

        self.body = QPlainTextEdit(readOnly=True)
        self.body.setFont(mono_font())
        self.body.setPlaceholderText("Select a commit or file to see details.")
        self.body.setFrameShape(QPlainTextEdit.Shape.NoFrame)
        self.highlighter = DiffHighlighter(self.body.document())

        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)
        lay.addWidget(self.header)
        lay.addWidget(self.body, 1)

    # Keep the old QPlainTextEdit-style surface for callers and the smoke test.
    def toPlainText(self) -> str:  # noqa: N802
        return self.body.toPlainText()

    def setPlainText(self, text: str) -> None:  # noqa: N802
        self.body.setPlainText(text)

    def set_repo(self, repo: str) -> None:
        self.repo = repo

    # -- header helpers -----------------------------------------------------
    @staticmethod
    def _esc(text: str) -> str:
        return (
            text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        )

    def _set_header(self, title: str, meta: list[tuple[str, str]]) -> None:
        """title: bold first line; meta: (label, value) pairs on one muted line."""
        muted = self.palette().color(self.palette().ColorRole.PlaceholderText).name()
        parts = [f"<div style='font-size:larger'><b>{self._esc(title)}</b></div>"]
        if meta:
            bits = [
                f"<span style='color:{muted}'>{self._esc(k)}</span>&nbsp;"
                f"{self._esc(v)}"
                for k, v in meta if v
            ]
            parts.append(
                f"<div style='margin-top:3px'>{'&nbsp;&nbsp;·&nbsp;&nbsp;'.join(bits)}</div>"
            )
        self.header.setText("".join(parts))
        self.header.show()

    # -- views --------------------------------------------------------------
    def show_file_diff(self, fr: FileRow) -> None:
        if fr.kind == "commit_file":
            where = fr.key[:7]
            diff = file_diff_commit(self.repo, fr.key, fr.path)
        else:
            where = "working tree, " + ("staged" if fr.staged else "unstaged")
            diff = file_diff_workdir(self.repo, fr.path, bool(fr.staged))
        status = {
            "A": "added", "M": "modified", "D": "deleted", "R": "renamed",
            "?": "untracked",
        }.get(fr.status, fr.status)
        self._set_header(fr.path, [("", status), ("in", where)])
        self.body.setPlainText(diff or "(no diff)")

    def show_workdir(self) -> None:
        """Detail view for the synthetic 'uncommitted changes' node."""
        _c, status = run_git(self.repo, ["status"])
        _s, staged = run_git(self.repo, ["diff", "--staged", "--stat"])
        _u, unstaged = run_git(self.repo, ["diff", "--stat"])
        self._set_header("Working tree", [("", "uncommitted changes")])
        parts = [
            status.rstrip(),
            "",
            "staged (git diff --staged --stat):",
            staged.rstrip() or "  (none)",
            "",
            "unstaged (git diff --stat):",
            unstaged.rstrip() or "  (none)",
        ]
        self.body.setPlainText("\n".join(parts))

    def show_commit(self, sha: str) -> None:
        code, meta = run_git(
            self.repo,
            ["show", "-s",
             "--pretty=format:%H%n%an <%ae>%n%ad (%ar)%n%P%n%s%n%n%b", sha],
        )
        _c2, files = run_git(
            self.repo, ["show", "--name-status", "--pretty=format:", sha]
        )
        if code != 0:
            self.header.hide()
            self.body.setPlainText(meta)
            return

        lines = meta.split("\n")
        full = lines[0] if lines else sha
        author = lines[1] if len(lines) > 1 else ""
        date = lines[2] if len(lines) > 2 else ""
        parents = lines[3] if len(lines) > 3 else ""
        subject = lines[4] if len(lines) > 4 else ""
        body = "\n".join(lines[5:]).strip()

        self._set_header(subject, [
            ("", author), ("", date), ("commit", full[:7]),
            ("parents", " ".join(p[:7] for p in parents.split()) or "(root)"),
        ])
        parts = []
        if body:
            parts += [body, ""]
        parts.append("changed files:")
        for fl in files.strip().split("\n"):
            if fl.strip():
                parts.append("  " + fl.strip())
        parts += ["", f"commit {full}", f"parents {parents or '(root)'}"]
        self.body.setPlainText("\n".join(parts))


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
    amendRequested = pyqtSignal(str, str, str)  # sha, subject, body
    stageAllRequested = pyqtSignal()
    unstageAllRequested = pyqtSignal()

    def __init__(self) -> None:
        super().__init__()
        self.msg = QPlainTextEdit()
        self.msg.setFont(ui_font())
        self.msg.setPlaceholderText(
            "Commit summary (first line)\n\nExtended description (optional)…"
        )

        self.stage_all_btn = QPushButton("Stage all")
        self.stage_all_btn.clicked.connect(self.stageAllRequested)
        self.unstage_all_btn = QPushButton("Unstage all")
        self.unstage_all_btn.clicked.connect(self.unstageAllRequested)
        self.btn = QPushButton("Commit")
        self.btn.clicked.connect(self._emit)
        self.cancel_btn = QPushButton("Cancel")
        self.cancel_btn.clicked.connect(self.exit_amend)
        self.cancel_btn.hide()
        self.staged_count = 0
        self.amend_sha: Optional[str] = None   # set while rewording HEAD
        self.msg.textChanged.connect(self._update_enabled)
        self.msg.installEventFilter(self)
        self._update_enabled()

        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        row.addWidget(self.stage_all_btn)
        row.addWidget(self.unstage_all_btn)
        row.addStretch(1)
        row.addWidget(self.cancel_btn)
        row.addWidget(self.btn)

        self.title = pane_title("Commit  ·  staged changes only")
        lay = QVBoxLayout(self)
        lay.setContentsMargins(8, 6, 8, 8)
        lay.setSpacing(4)
        lay.addWidget(self.title)
        lay.addWidget(self.msg, 1)
        lay.addLayout(row)

    # -- amend mode: reword HEAD's message, nothing else ---------------------
    def enter_amend(self, sha: str, message: str) -> None:
        self.amend_sha = sha
        self.msg.setPlainText(message.rstrip("\n"))
        self.title.setText(f"Amend  ·  {sha[:7]}  ·  message only".upper())
        self.cancel_btn.show()
        self.msg.setFocus()
        self._update_enabled()

    def exit_amend(self) -> None:
        self.amend_sha = None
        self.msg.clear()
        self.title.setText("Commit  ·  staged changes only".upper())
        self.cancel_btn.hide()
        self._update_enabled()

    def eventFilter(self, obj, e) -> bool:  # noqa: N802
        if (obj is self.msg and self.amend_sha
                and e.type() == QEvent.Type.KeyPress
                and e.key() == Qt.Key.Key_Escape):
            self.exit_amend()
            return True
        return super().eventFilter(obj, e)

    def set_staged_count(self, n: int) -> None:
        self.staged_count = n
        self.stage_all_btn.setEnabled(True)
        self.unstage_all_btn.setEnabled(n > 0)
        self._update_enabled()

    def _update_enabled(self) -> None:
        has_summary = bool(self.msg.toPlainText().strip().split("\n")[0].strip())
        if self.amend_sha:
            self.btn.setText("Amend")
            self.btn.setEnabled(has_summary)
            self.btn.setToolTip("Rewrite the last commit's message (staged files are not included)")
            return
        ok = has_summary and self.staged_count > 0
        self.btn.setEnabled(ok)
        if self.staged_count == 0:
            self.btn.setToolTip("Nothing is staged — tick files in the tree first")
            self.btn.setText("Commit")
        else:
            self.btn.setToolTip("" if has_summary else "Enter a summary line first")
            n = self.staged_count
            self.btn.setText(f"Commit {n} file{'s' if n != 1 else ''}")

    def _emit(self) -> None:
        text = self.msg.toPlainText().strip("\n")
        lines = text.split("\n")
        subject = lines[0].strip() if lines else ""
        body = "\n".join(lines[1:]).strip()
        if self.amend_sha:
            self.amendRequested.emit(self.amend_sha, subject, body)
        else:
            self.commitRequested.emit(subject, body)

    def clear_message(self) -> None:
        self.msg.clear()


# --------------------------------------------------------------------------- #
# AI pane — natural language -> git, via the Lamsystems-commander gate         #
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

    # -- lamsystems-gui (OpenAI-compatible) helpers -------------------------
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
            self.chunk.emit("[AI unavailable] Could not reach lamsystems-gui at "
                            f"{LMSTUDIO_BASE}. Start lamsystems-gui and its local server.\n")
            self.done.emit()
            return

        if not COMMANDER_PY:
            self.chunk.emit("[AI unavailable] The commander gate is not set up. Set "
                            "commander_python in ~/.config/LamSystems/Gitlam.conf "
                            "(see README, Configuration).\n")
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
            self.chunk.emit(f"[AI error] lamsystems-gui request failed: {exc}\n")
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
        self.view.setFont(mono_font())
        self.view.setPlaceholderText(
            "Plain-English git. Runs safe git verbs only, through the "
            "commander gate.\nCannot discard, reset, rebase or clear locks."
        )
        self.title = pane_title("Assistant  ·  lamsystems-gui: checking…")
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
        lay.setContentsMargins(8, 6, 8, 8)
        lay.setSpacing(4)
        lay.addWidget(self.title)
        lay.addWidget(self.view, 1)
        lay.addLayout(row)

        self._probe: Optional[LmStudioProbe] = None
        self.check_server()

    def check_server(self) -> None:
        """Ask lamsystems-gui what is loaded, off the UI thread; update the title."""
        if self._probe and self._probe.isRunning():
            return
        self._probe = LmStudioProbe()
        self._probe.result.connect(self._set_status)
        self._probe.start()

    def _set_status(self, model: str) -> None:
        # The server may report a model as its full path; show the file name.
        name = os.path.basename(model.rstrip("/"))
        for ext in (".gguf", ".GGUF"):
            if name.endswith(ext):
                name = name[: -len(ext)]
        state = f"lamsystems-gui: {name}" if name else "lamsystems-gui: not running"
        self.title.setText(f"Assistant  ·  {state}".upper())
        self.title.setToolTip(model)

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
        self.check_server()


class LmStudioProbe(QThread):
    """One GET /models with a short timeout; emits the model id or ''."""

    result = pyqtSignal(str)

    def run(self) -> None:
        try:
            with urllib.request.urlopen(LMSTUDIO_BASE + "/models", timeout=2) as r:
                data = json.loads(r.read().decode())
                self.result.emit(data["data"][0]["id"])
        except Exception:
            self.result.emit("")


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
    def __init__(self, repos: list[str], active: int = 0) -> None:
        super().__init__()
        if isinstance(repos, str):          # single path still accepted
            repos = [repos]
        repos = [os.path.realpath(r) for r in repos] or [os.getcwd()]
        active = max(0, min(active, len(repos) - 1))
        repo = repos[active]
        self.repo = repo
        # Per-tab memory of expanded rows, keyed by repo path.
        self._tab_expanded: dict[str, set[str]] = {}
        self.setWindowTitle(f"Gitlam — {repo}")
        self.resize(1200, 780)

        # Status bar: transient messages on the left, branch state on the right.
        self.branch_label = QLabel()
        self.branch_label.setContentsMargins(6, 0, 6, 0)
        self.statusBar().addPermanentWidget(self.branch_label)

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
        self.commit_panel.amendRequested.connect(self._do_amend)
        self.graph.commitActivated.connect(self._edit_message)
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

        # Repo tabs above the panes. One set of panes; a tab click re-points
        # them at that repo (same path Open Repo always took).
        self.tabs = QTabBar()
        self.tabs.setTabsClosable(True)
        self.tabs.setExpanding(False)
        self.tabs.setDocumentMode(True)
        self.tabs.setElideMode(Qt.TextElideMode.ElideMiddle)
        self.tabs.blockSignals(True)
        for r in repos:
            self._add_tab(r)
        self.tabs.setCurrentIndex(active)
        self.tabs.blockSignals(False)
        self.tabs.currentChanged.connect(self._on_tab_changed)
        self.tabs.tabCloseRequested.connect(self._on_tab_close)

        central = QWidget()
        cl = QVBoxLayout(central)
        cl.setContentsMargins(0, 0, 0, 0)
        cl.setSpacing(0)
        cl.addWidget(self.tabs)
        cl.addWidget(outer, 1)
        self.setCentralWidget(central)

        # Toolbar for streamed actions -------------------------------------
        self.action_runner = GitProcess(repo)
        self.action_runner.output.connect(self.terminal._append)
        self.action_runner.finished.connect(lambda _c: self.refresh())

        self._build_toolbar()
        # Tabs are saved on open/close/switch, not here, so a test harness
        # constructing a window doesn't overwrite the user's saved set.
        self.refresh()

    # -- toolbar ------------------------------------------------------------
    def _build_toolbar(self) -> None:
        tb = QToolBar("Actions")
        tb.setMovable(False)
        tb.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        tb.setIconSize(QSize(16, 16))
        self.addToolBar(tb)
        self.actions: dict[str, QAction] = {}

        def add(label: str, slot, icon: str = "", shortcut: str = "",
                tip: str = "") -> QAction:
            # Icons come from the desktop theme (Breeze ships the vcs-* set);
            # with no theme the label alone is shown, so nothing is lost.
            act = QAction(QIcon.fromTheme(icon), label, self)
            if shortcut:
                act.setShortcut(QKeySequence(shortcut))
            act.setToolTip(f"{tip or label}  ({shortcut})" if shortcut else (tip or label))
            act.triggered.connect(slot)
            tb.addAction(act)
            self.actions[label] = act
            return act

        add("Refresh", self.refresh, "view-refresh", "Ctrl+R",
            "Re-read the repo and redraw every pane")
        tb.addSeparator()
        # Sync
        add("Fetch", lambda: self._action(["fetch", "--all", "--prune"]),
            "vcs-update-cvs-cervisia", "", "git fetch --all --prune")
        add("Pull", lambda: self._action(["pull"]), "vcs-pull", "Ctrl+Shift+L",
            "git pull")
        add("Push", lambda: self._action(["push"]), "vcs-push", "Ctrl+Shift+P",
            "git push")
        tb.addSeparator()
        # Work
        add("Commit", self._commit, "vcs-commit", "Ctrl+Return",
            "Focus the commit composer")
        add("Stash", lambda: self._action(["stash"]), "document-save",
            "", "git stash")
        add("Pop", lambda: self._action(["stash", "pop"]), "document-revert",
            "", "git stash pop")
        tb.addSeparator()
        # Branch
        add("Branch", self._branch, "vcs-branch", "Ctrl+B", "Create a branch")
        add("Checkout", self._checkout, "vcs-switch", "", "Check out a branch")
        add("Merge", self._merge, "vcs-merge", "", "Merge a branch into HEAD")
        tb.addSeparator()
        # History
        add("Undo", self._undo, "edit-undo", "", "git reset --soft HEAD~1")
        add("Redo", self._redo, "edit-redo", "", "git reset --soft HEAD@{1}")

        # Repo-level action on the right of the toolbar.
        spacer = QWidget()
        spacer.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        tb.addWidget(spacer)
        add("Open Repo…", self._open_repo, "folder-open", "Ctrl+O")
        add("Init Repo…", self._init_repo, "folder-new", "Ctrl+N",
            "git init a folder and drop the repo template in")

        # Clear locks lives in the status bar, not the toolbar: always visible
        # at any window width (toolbar overflow would hide a widget entirely),
        # and visually apart from the git verbs to signal it is special.
        lock_icon = QIcon.fromTheme("unlock")
        lock_btn = QPushButton(
            lock_icon, "Clear locks" if not lock_icon.isNull()
            else "\U0001f513 Clear locks"
        )
        lock_btn.setFlat(True)
        lock_btn.setToolTip("Delete stale *.lock files in .git (guarded, human-only)")
        lock_btn.clicked.connect(self._clear_locks)
        self.statusBar().addPermanentWidget(lock_btn)
        self.lock_btn = lock_btn
        self._lock_label = lock_btn.text()
        self._lock_style_idle = "QPushButton { padding: 2px 8px; }"
        self._lock_style_hot = (
            "QPushButton { background-color: #c0392b; color: white;"
            " font-weight: bold; border-radius: 3px; padding: 2px 8px; }"
            "QPushButton:hover { background-color: #e74c3c; }"
        )
        self._update_lock_button()

    def _update_lock_button(self) -> None:
        """Red with a count while *.lock files exist in .git; plain otherwise."""
        locks = find_lock_files(self.repo)
        if locks:
            self.lock_btn.setFlat(False)
            self.lock_btn.setStyleSheet(self._lock_style_hot)
            self.lock_btn.setText(f"{self._lock_label} ({len(locks)})")
            rel = [os.path.relpath(p, self.repo) for p in locks]
            self.lock_btn.setToolTip("Stale lock files:\n" + "\n".join(rel))
        else:
            self.lock_btn.setFlat(True)
            self.lock_btn.setStyleSheet(self._lock_style_idle)
            self.lock_btn.setText(self._lock_label)
            self.lock_btn.setToolTip(
                "Delete stale *.lock files in .git (guarded, human-only)"
            )

    def changeEvent(self, e) -> None:  # noqa: N802
        # Re-check locks when the window comes back to the front: a crashed
        # git elsewhere leaves a lock behind with no Gitlam action to poll on.
        if e.type() == QEvent.Type.ActivationChange and self.isActiveWindow():
            self._update_lock_button()
        super().changeEvent(e)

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

    # -- reword HEAD (human-only; --amend stays on the AI deny list) -----------
    def _edit_message(self, sha: str) -> None:
        """Load a commit's message into the composer for amending (HEAD only)."""
        if sha == WORKDIR:
            return
        if sha != head_sha(self.repo):
            self._toast("Only the last commit can be reworded safely.")
            return
        _c, msg = run_git(self.repo, ["show", "-s", "--format=%B", sha])
        self.commit_panel.enter_amend(sha, msg)

    def _head_is_pushed(self) -> bool:
        """True if HEAD is already contained in the upstream branch."""
        code, up = run_git(self.repo, ["rev-parse", "--abbrev-ref", "@{upstream}"])
        if code != 0:
            return False
        code, _ = run_git(self.repo, ["merge-base", "--is-ancestor", "HEAD", up.strip()])
        return code == 0

    def _do_amend(self, sha: str, subject: str, body: str) -> None:
        subject = subject.strip()
        if not subject:
            self._toast("Enter a commit summary on the first line.")
            return
        if sha != head_sha(self.repo):
            self._toast("HEAD has moved since you started editing — cancelled.")
            self.commit_panel.exit_amend()
            return
        text = f"Rewrite the message of {sha[:7]}?\n\nOnly the message changes; staged files are left alone."
        if self._head_is_pushed():
            text += ("\n\nThis commit has already been pushed. Amending gives it a new "
                     "sha, and the next push will need --force.")
        if not self._confirm("Amend commit message", text):
            return
        # --only: never fold the index into the amended commit.
        args = ["commit", "--amend", "--only", "-m", subject]
        if body:
            args += ["-m", body]
        code, out = run_git(self.repo, args)
        self.terminal._append("$ git " + " ".join(args) + "\n" + out + "\n")
        if code == 0:
            self.commit_panel.exit_amend()
            self._toast("Message amended.")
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

    def _busy(self) -> bool:
        return self.action_runner.busy() or self.terminal.runner.busy()

    def _switch_repo(self, path: str) -> None:
        """Re-point every pane at `path`. Called by the tab bar; everything
        else goes through _open_tab so the tab strip stays the source of
        truth for which repos are open."""
        path = os.path.realpath(path)
        self._tab_expanded[self.repo] = set(self.expanded)
        self.repo = path
        self.expanded = set(self._tab_expanded.get(path, ()))
        self.detail.set_repo(path)
        self.terminal.set_repo(path)
        self.ai.set_repo(path)
        self.action_runner.repo = path
        # The composer belongs to one repo: drop any amend in progress and any
        # half-typed message, so nothing written for one repo lands in another.
        self.commit_panel.exit_amend()
        self.refresh()

    def _tab_index(self, path: str) -> int:
        path = os.path.realpath(path)
        for i in range(self.tabs.count()):
            if self.tabs.tabData(i) == path:
                return i
        return -1

    def _add_tab(self, path: str) -> int:
        path = os.path.realpath(path)
        i = self._tab_index(path)
        if i >= 0:
            return i
        i = self.tabs.addTab(os.path.basename(path.rstrip("/")) or path)
        self.tabs.setTabData(i, path)
        self.tabs.setTabToolTip(i, path)
        return i

    def _open_tab(self, path: str) -> None:
        """Open `path` in a tab (or jump to its tab) and make it active."""
        i = self._add_tab(path)
        if i == self.tabs.currentIndex():
            self._switch_repo(path)      # same tab, e.g. just initialised
        else:
            self.tabs.setCurrentIndex(i)  # -> _on_tab_changed
        self._save_tabs()

    def _on_tab_changed(self, idx: int) -> None:
        if idx < 0:
            return
        path = self.tabs.tabData(idx)
        if not path or path == self.repo:
            return
        if self._busy():
            # Block the switch while git is running; snap the bar back.
            self._toast("A git command is still running — wait for it before switching repo.")
            back = self._tab_index(self.repo)
            if back >= 0:
                self.tabs.blockSignals(True)
                self.tabs.setCurrentIndex(back)
                self.tabs.blockSignals(False)
            return
        self._switch_repo(path)
        self._save_tabs()

    def _on_tab_close(self, idx: int) -> None:
        if self.tabs.count() <= 1:
            self._toast("Can't close the last repo tab.")
            return
        if self._busy():
            self._toast("A git command is still running — wait for it before closing a tab.")
            return
        path = self.tabs.tabData(idx)
        self._tab_expanded.pop(path, None)
        self.tabs.removeTab(idx)      # if it was current, Qt picks a neighbour
        self._save_tabs()             # -> _on_tab_changed switches the panes

    def _save_tabs(self) -> None:
        paths = [self.tabs.tabData(i) for i in range(self.tabs.count())]
        save_tabs([p for p in paths if p], self.tabs.currentIndex())

    def _open_repo(self) -> None:
        path = QFileDialog.getExistingDirectory(self, "Open repository", self.repo)
        if not path:
            return
        if not is_git_repo(path):
            if self._confirm(
                "Not a repository",
                f"{path}\n\nis not a git repository. Initialise one there?",
            ):
                self._init_repo(path)
            return
        self._open_tab(path)

    def _init_repo(self, path: str = "") -> None:
        """git init a folder, drop the repo template in, open it."""
        if not path:
            path = QFileDialog.getExistingDirectory(
                self, "Initialise a repository in…", os.path.dirname(self.repo)
            )
            if not path:
                return
        path = os.path.realpath(path)
        if is_git_repo(path):
            self._open_tab(path)
            self._toast("Already a git repository — opened it.")
            return

        folder = os.path.basename(path.rstrip("/"))
        project, ok = QInputDialog.getText(
            self, "Init repository", "Project name:", text=folder
        )
        if not ok:
            return
        project = project.strip() or folder
        if not self._confirm(
            "Init repository",
            f"Initialise a git repository in\n{path}\n\nand copy the repo "
            f"template in as “{project}”?",
        ):
            return

        code, out = git_init(path)
        self.terminal._append(f"$ git init   ({path})\n{out}\n[exit {code}]\n")
        if code != 0 or not is_git_repo(path):
            self._toast("git init failed — see the terminal pane.")
            return

        written, skipped, found = apply_repo_template(path, project)
        self._open_tab(path)
        if not REPO_TEMPLATE_DIR:
            self._toast("Initialised. No template folder set (repo_template_dir, see README).")
        elif not found:
            self._toast(f"Initialised. Template folder not found: {REPO_TEMPLATE_DIR}")
        else:
            msg = f"Initialised with {', '.join(written) or 'no new files'}"
            if skipped:
                msg += f" (kept existing {', '.join(skipped)})"
            self._toast(msg + ". Stage and commit when ready.")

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
        self.graph.head_sha = head_sha(self.repo)
        self.graph.set_items(items)

        _c, status = run_git(self.repo, ["status", "-sb"])
        head = status.splitlines()[0] if status else ""
        self.branch_label.setText(self._branch_summary(head))
        self._update_action_states(head)
        self._update_lock_button()
        self.setWindowTitle(f"Gitlam — {os.path.basename(self.repo)}")
        # The detail pane only repainted on a row click, so after an action
        # (commit, stash, clear locks) it kept showing the previous state —
        # most visibly the old "uncommitted changes" text after a commit
        # removed the WIP node. Re-show whatever the tree is now.
        if wip is not None:
            self.detail.show_workdir()
        elif self.graph.head_sha:
            self.detail.show_commit(self.graph.head_sha)

    def _update_action_states(self, head_line: str) -> None:
        """Grey out actions that cannot do anything right now."""
        staged = sum(1 for f in workdir_files(self.repo) if f["staged"])
        self.commit_panel.set_staged_count(staged)

        has_upstream = "..." in head_line
        push = self.actions.get("Push")
        if push:
            push.setEnabled(has_upstream)
            push.setToolTip(
                "git push  (Ctrl+Shift+P)" if has_upstream
                else "No upstream for this branch — push from the terminal with -u"
            )
        pull = self.actions.get("Pull")
        if pull:
            pull.setEnabled(has_upstream)

        _c, stashes = run_git(self.repo, ["stash", "list"])
        has_stash = bool(stashes.strip())
        pop = self.actions.get("Pop")
        if pop:
            pop.setEnabled(has_stash)
            pop.setToolTip("git stash pop" if has_stash else "Stash is empty")

    @staticmethod
    def _branch_summary(line: str) -> str:
        """'## main...origin/main [ahead 2, behind 1]' -> 'main ⇄ origin/main  ↑2 ↓1'."""
        line = line.lstrip("# ").strip()
        if not line:
            return ""
        extra = ""
        if "[" in line:
            line, extra = line.split("[", 1)
            extra = extra.rstrip("]")
        if "..." in line:
            local, remote = line.split("...", 1)
            text = f"{local.strip()} ⇄ {remote.strip()}"
        else:
            text = line.strip()
        marks = []
        for part in extra.split(","):
            part = part.strip()
            if part.startswith("ahead"):
                marks.append("↑" + part.split()[-1])
            elif part.startswith("behind"):
                marks.append("↓" + part.split()[-1])
            elif part == "gone":
                marks.append("remote gone")
        return text + ("   " + " ".join(marks) if marks else "")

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
        menu.setToolTipsVisible(True)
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
                    ("Edit message…", lambda: self._edit_message(sha), False),
                    (None, None, False),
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
            if label == "Edit message…" and isinstance(item, Row) \
                    and item.commit.sha != head_sha(self.repo):
                act.setEnabled(False)
                act.setToolTip("Only the last commit can be reworded safely")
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
        """Non-modal: shows in the status bar for a few seconds."""
        self.statusBar().showMessage(text, 6000)


# --------------------------------------------------------------------------- #
# Entry point                                                                 #
# --------------------------------------------------------------------------- #

def _settings() -> QSettings:
    return QSettings("LamSystems", "Gitlam")


def save_tabs(paths: list[str], active: int) -> None:
    st = _settings()
    st.setValue("tabs", [os.path.realpath(p) for p in paths])
    st.setValue("active_tab", int(active))


def load_tabs() -> tuple[list[str], int]:
    """Saved tabs, minus any folder that is no longer a git repo."""
    st = _settings()
    raw = st.value("tabs", [], type=list) or []
    paths: list[str] = []
    for p in raw:
        p = os.path.realpath(str(p))
        if is_git_repo(p) and p not in paths:
            paths.append(p)
    active = st.value("active_tab", 0, type=int)
    return paths, max(0, min(active, len(paths) - 1)) if paths else 0


def resolve_repos(argv: list[str]) -> tuple[list[str], int]:
    """Tabs to open and which is active: the saved set, plus a path given on
    the command line (opened and made active). With nothing saved, fall back
    to the shell's cwd if it is a repo, else Gitlam's own folder."""
    paths, active = load_tabs()
    if len(argv) > 1 and is_git_repo(argv[1]):
        p = os.path.realpath(argv[1])
        if p not in paths:
            paths.append(p)
        active = paths.index(p)
    if paths:
        return paths, active
    if is_git_repo(os.getcwd()):
        return [os.path.realpath(os.getcwd())], 0
    here = os.path.dirname(os.path.realpath(__file__))
    if is_git_repo(here):
        return [here], 0
    return [], 0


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

    repos, active = resolve_repos(sys.argv)
    init_target = None
    if not repos:
        picked = QFileDialog.getExistingDirectory(None, "Open a git repository")
        if not picked:
            return
        if is_git_repo(picked):
            repos, active = [os.path.realpath(picked)], 0
        else:
            ans = QMessageBox.question(
                None, "Gitlam",
                f"{picked}\n\nis not a git repository. Initialise one there?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if ans != QMessageBox.StandardButton.Yes:
                return
            # Open the window on the folder as-is; the init flow runs inside
            # it so its output lands in the terminal pane like any action.
            init_target = os.path.realpath(picked)
            repos, active = [init_target], 0

    win = MainWindow(repos, active)
    win.show()
    if init_target:
        win._init_repo(init_target)
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
