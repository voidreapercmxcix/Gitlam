# SPDX-License-Identifier: PolyForm-Shield-1.0.0
# Copyright (c) 2026 James
"""Offscreen smoke test for gitlam. Run: python3 _smoke_test.py
Exercises graph layout, expandable tree, staging, diffs, commit rules, the AI
allowlist, context-menu plumbing, and discard safety — no display, no real
deletion, no real commit.
"""
import os, sys, traceback
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

HERE = os.path.dirname(os.path.realpath(__file__))
sys.path.insert(0, HERE)

errors = []
def _hook(exctype, value, tb):
    text = "".join(traceback.format_exception(exctype, value, tb))
    errors.append(text)
    print("ERROR:\n" + text)
sys.excepthook = _hook

import gitlam as G
from PyQt6.QtWidgets import QApplication

# 1) Lane layout over a small synthetic DAG (a merge + a branch).
commits = [
    G.Commit("m3", ["c1", "b2"], ["HEAD -> main"], "a", "d", "merge"),
    G.Commit("b2", ["c1"], ["feature"], "a", "d", "feature work"),
    G.Commit("c1", ["root"], [], "a", "d", "c1"),
    G.Commit("root", [], ["tag: v1"], "a", "d", "root"),
]
rows = G.layout_graph(commits)
assert len(rows) == 4 and len(rows[0].lanes_after) >= 2
print("layout_graph: OK (%d rows, max lanes=%d)" % (
    len(rows), max(len(r.lanes_after) for r in rows)))

# 1b) Lane colours: a branch keeps one colour tip-to-root, the side branch
#     gets a different one, and colours never depend on hash() salting.
by_sha = {r.commit.sha: r for r in rows}
assert by_sha["m3"].color == by_sha["c1"].color == by_sha["root"].color, \
    "first-parent chain must share one colour"
assert by_sha["b2"].color != by_sha["m3"].color, "side branch needs its own colour"
assert G.layout_graph(commits)[0].color == rows[0].color
assert G.lane_color(3).name() == G.LANE_COLORS[3]
# merge row: the lane opened for the second parent is marked as starting at
# the node (not passing through from above).
m3 = by_sha["m3"]
j = m3.lanes_after.index("b2")
assert j >= len(m3.lanes_before) or m3.lanes_before[j] != "b2"
print("lane colours: OK (stable, one per branch, merge lane starts at node)")

# 2) Real render of commit rows.
app = QApplication.instance() or QApplication(sys.argv)
win = G.MainWindow(HERE)
win.graph.set_items(rows)
pix = win.graph.grab()
assert not pix.isNull()
print("render: OK (pixmap %dx%d)" % (pix.width(), pix.height()))

# 3) Repo load + commit detail + commit_files.
real = G.load_commits(HERE)
print("load_commits: OK (%d commits)" % len(real))
if real:
    win.detail.show_commit(real[0].sha)
    assert "commit" in win.detail.toPlainText().lower()
    assert G.commit_files(HERE, real[0].sha), "no files for newest commit"
    root_cf = G.commit_files(HERE, real[-1].sha)
    assert any(p.endswith("README.md") for _s, p in root_cf), root_cf
    print("commit detail + commit_files: OK")

# 4) Working tree. A clean checkout has nothing to show, so drop in an untracked
#    probe file for steps 4-6 and remove it straight after.
smoke_probe = os.path.join(HERE, ".__gitlam_smoke_probe")
with open(smoke_probe, "w") as fh:
    fh.write("probe\n")
import atexit
atexit.register(lambda: os.path.exists(smoke_probe) and os.remove(smoke_probe))
wf = G.workdir_files(HERE)
assert wf and all("status" in f and "staged" in f for f in wf)
print("workdir_files: OK (%d files)" % len(wf))

# 5) WIP node on top + expansion inserts file rows.
win.refresh()
assert win.graph.items and win.graph.items[0].commit.sha == G.WORKDIR
win.expanded.add(G.WORKDIR)
win.refresh()
file_rows = [it for it in win.graph.items if isinstance(it, G.FileRow)]
assert file_rows and file_rows[0].kind == "workdir_file"
win.graph.grab()
print("expandable tree: OK (%d file rows under WIP)" % len(file_rows))

# 6) File diff view + highlighter.
win.detail.show_file_diff(file_rows[0])
assert win.detail.toPlainText().strip() and win.detail.highlighter is not None
print("diff view: OK")
os.remove(smoke_probe)

# 6b) Init Repo: template copy fills the three init placeholders, never
#     overwrites an existing file, and tolerates a missing template folder.
import tempfile, shutil
tdir = tempfile.mkdtemp(prefix="gitlam-tmpl-")
open(os.path.join(tdir, "CLAUDE.md"), "w").write(
    "rules for <PROJECT NAME> / <REPO FOLDER NAME> / <command>\n")
open(os.path.join(tdir, "STATUS.md"), "w").write("<PROJECT NAME> <YYYY-MM-DD>\n")
rdir = tempfile.mkdtemp(prefix="gitlam-init-")
open(os.path.join(rdir, "STATUS.md"), "w").write("keep me\n")
_saved = G.REPO_TEMPLATE_DIR
G.REPO_TEMPLATE_DIR = tdir
code, _ = G.git_init(rdir)
assert code == 0 and G.is_git_repo(rdir)
written, skipped, found = G.apply_repo_template(rdir, "Proj X")
assert found and written == ["CLAUDE.md"] and skipped == ["STATUS.md"]
txt = open(os.path.join(rdir, "CLAUDE.md")).read()
assert "Proj X" in txt and os.path.basename(rdir) in txt and "<command>" in txt
assert open(os.path.join(rdir, "STATUS.md")).read() == "keep me\n"
G.REPO_TEMPLATE_DIR = "/definitely/not/here"
assert G.apply_repo_template(rdir, "x") == ([], [], False)
G.REPO_TEMPLATE_DIR = ""            # the shipped default: no template set
assert G.apply_repo_template(rdir, "x") == ([], [], False)
G.REPO_TEMPLATE_DIR = _saved
shutil.rmtree(tdir); shutil.rmtree(rdir)
print("init repo + template: OK")

# 7) Commit composer parsing.
cp = G.CommitPanel()
captured = {}
cp.commitRequested.connect(lambda s, b: captured.update(subject=s, body=b))
cp.msg.setPlainText("Add feature X\n\nLonger description\nsecond line")
cp._emit()
assert captured["subject"] == "Add feature X"
assert captured["body"] == "Longer description\nsecond line"
print("commit composer: OK")

# 7b) Amend mode routes to amendRequested, never commitRequested, and exits clean.
amended = {}
cp.amendRequested.connect(lambda s, su, b: amended.update(sha=s, subject=su, body=b))
captured.clear()
cp.enter_amend("abc1234def", "old subject\n\nold body\n")
assert cp.btn.text() == "Amend" and not cp.cancel_btn.isHidden()
cp.msg.setPlainText("new subject\n\nnew body")
cp._emit()
assert amended == {"sha": "abc1234def", "subject": "new subject", "body": "new body"}
assert not captured, "amend must not fire a normal commit"
cp.exit_amend()
assert cp.amend_sha is None and cp.msg.toPlainText() == "" and cp.cancel_btn.isHidden()
print("amend mode: OK")

# 8) AI allowlist: safe verbs pass; destructive verbs + flags denied.
w = G.AiWorker(HERE, "x")
ok_cases = ["status -sb", "log --oneline", "checkout main", "commit -m hi",
            "merge feature", "diff", "add file.txt"]
deny_cases = ["reset --hard", "rebase -i HEAD~2", "revert HEAD",
              "cherry-pick abc", "clean -fd", "restore .",
              "commit --amend -m x", "push --force", "checkout -f main",
              "rm -f .git/index.lock", "reboot"]
for c in ok_cases:
    assert w._git_from_args(c) is not None, "should allow: " + c
for c in deny_cases:
    assert w._git_from_args(c) is None, "should DENY: " + c
print("AI allowlist: OK (%d allowed, %d denied)" % (len(ok_cases), len(deny_cases)))

# 9) Context-menu event plumbing (QContextMenuEvent uses pos()/globalPos()).
from PyQt6.QtGui import QContextMenuEvent
from PyQt6.QtCore import QPoint
gv = G.GraphView()
gv.set_items(rows)
seen = {}
gv.contextRequested.connect(lambda item, pos: seen.update(item=item, pos=pos))
gv.contextMenuEvent(
    QContextMenuEvent(QContextMenuEvent.Reason.Mouse, QPoint(30, 2), QPoint(300, 200)))
assert "item" in seen
print("context-menu event: OK (item=%s)" % type(seen["item"]).__name__)

# 10) Discard safety: untracked files must NOT be hard-deleted.
tmp_rel = ".__gitlam_discard_probe"
tmp_abs = os.path.join(HERE, tmp_rel)
with open(tmp_abs, "w") as fh:
    fh.write("probe\n")
try:
    fr_u = G.FileRow("workdir_file", G.WORKDIR, 0, "?", tmp_rel, False, True)
    win._confirm = lambda *a, **k: False           # declined -> no-op
    win._discard_file(fr_u)
    assert os.path.exists(tmp_abs), "declined discard removed the file!"
    trashed = []
    win._confirm = lambda *a, **k: True             # confirmed -> Trash route
    win._trash = lambda p: (trashed.append(p) or True)
    win._discard_file(fr_u)
    assert trashed == [tmp_abs], "discard did not route through Trash"
    assert os.path.exists(tmp_abs), "discard hard-deleted despite Trash route"
    print("discard safety: OK (untracked -> Trash, never rm)")
finally:
    if os.path.exists(tmp_abs):
        os.remove(tmp_abs)

# 11) Pane separators: stylesheet applies cleanly, handles are 6px, renders OK.
app.setStyleSheet(G.SPLITTER_QSS)
from PyQt6.QtWidgets import QSplitter
central = win.centralWidget()        # tab bar on top, outer vertical splitter below
outer = next(s for s in central.findChildren(QSplitter) if s.parent() is central)
assert outer.handleWidth() == 6, outer.handleWidth()
top = outer.widget(0)                # top horizontal splitter (graph | right)
assert top.handleWidth() == 6, top.handleWidth()
assert "#4a4a4a" in G.SPLITTER_QSS and "QSplitter::handle" in G.SPLITTER_QSS
win.grab()                           # re-render whole window with the QSS applied
print("pane separators: OK (handleWidth=6, line #4a4a4a)")

if errors:
    print("PAINT/RUNTIME ERRORS:\n" + "\n".join(errors))
    sys.exit(1)
print("ALL CHECKS PASSED")
