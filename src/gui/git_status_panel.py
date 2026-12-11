import subprocess
import uuid
from pathlib import Path

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QLabel, QPushButton, QLineEdit,
    QScrollArea, QFrame, QProgressBar, QComboBox, QMessageBox, QInputDialog,
    QApplication,
)

from src.config.settings import Settings, RepoInfo, RepoSync
from src.core.repo_scanner import (
    RepoScannerThread, RepoStatus, GitHubSyncThread, RemoteRepo,
    RemoteHeadsThread, SyncCheckThread, SyncReport, classify_sync,
    newest_first,
)
from src.core.git_operations import GitWorker, CloneWorker
from src.core.process_launcher import (
    LaunchWorker, build_wt_command, escape_prompt,
)
from src.core.agent_ladder import ensure_ladder, SIZING_POLICY, TEAM_POLICY
from src.core.new_project import (
    create_blank_repo, apply_pending_renames, new_project_prompt,
)
from src.gui.widgets.repo_status_card import RepoStatusCard
from src.gui.widgets.log_output import LogOutput
from src.gui.commit_confirm_dialog import CommitConfirmDialog


AUTO_COMMIT_PROMPT = (
    "You are an autonomous git committer. Review all uncommitted changes in "
    "this repository and create well-formed commits, then exit. Procedure: "
    "(1) Run `git status` and `git diff HEAD` to inspect every change. "
    "(2) Group related changes into logical commits — one focused change per "
    "commit. A single commit is fine if everything is one coherent change. "
    "(3) For each group, stage only the relevant files with `git add <paths>` "
    "(never `git add -A` or `git add .`), then commit with a concise message "
    "in imperative mood (~70 char first line, why-focused if non-obvious). "
    "(4) Do NOT push. Do NOT modify any code — only commit existing changes. "
    "(5) Skip files that look sensitive (.env, credentials, keys, tokens) or "
    "unintentional (build artifacts, logs, .DS_Store) — leave them unstaged "
    "and note them. (6) When done, run `git status` to confirm, summarize "
    "what you committed in one line, and exit."
)


# Urgency ladder for the Status sort, most urgent first. First match wins, so
# order matters: behind+modified has to precede plain behind. Single source of
# truth for both _urgency_rank() and the sort dropdown's tooltip — these were
# two hand-maintained lists that had already drifted apart.
#
# "error" leads rather than trailing: an errored repo (vanished path, unreadable
# git dir) already paints the same red dot as diverged, so burying it below the
# clean repos put a red card at the bottom of an "urgent first" sort.
URGENCY_TIERS = (
    ("error", lambda s: bool(s.error)),
    ("diverged", lambda s: s.diverged),
    ("behind+modified", lambda s: s.behind > 0 and s.modified_count > 0),
    ("behind", lambda s: s.behind > 0),
    ("modified", lambda s: s.modified_count > 0),
    ("ahead", lambda s: s.ahead > 0),
    ("unpushed", lambda s: bool(s.unpushed_branches) or s.no_remote),
    ("untracked", lambda s: s.untracked_count > 0),
    ("stash", lambda s: s.stash_count > 0),
    ("clean", lambda s: True),
)

# Not yet scanned is unknown, not healthy — it sorts below every scanned tier
# (including clean) so a pending scan never outranks a real result.
UNSCANNED_RANK = len(URGENCY_TIERS)

URGENCY_TOOLTIP = " → ".join(name for name, _ in URGENCY_TIERS) + " → unscanned"


def _urgency_rank(status) -> int:
    """Lower = more urgent. Pure so it can be tested without a QApplication."""
    for rank, (_, matches) in enumerate(URGENCY_TIERS):
        if matches(status):
            return rank
    return UNSCANNED_RANK


def _plural(n: int, word: str) -> str:
    return f"{n} {word}" if n == 1 else f"{n} {word}s"


def log_repo_sync(log, sync: RepoSync):
    """Report what ``Settings.sync_repos`` changed in the repo list."""
    for old, new in sync.moved:
        log.log_ok(f"Followed rename {Path(old).name} → {Path(new).name}")
    if sync.added:
        log.log_info(f"Discovered {_plural(sync.added, 'new repo')}")
    if sync.missing:
        names = ", ".join(r.label for r in sync.missing)
        log.log_info(f"Removed {_plural(len(sync.missing), 'repo')} whose "
                     f"folder is gone: {names}")
    if sync.foreign:
        log.log_info(f"Dropped {_plural(len(sync.foreign), 'repo')} outside "
                     "this account's folder")


def sync_prompt_lines(report: SyncReport) -> list[str]:
    """One line per out-of-sync repo for the pre-launch dialog. Pure for tests."""
    lines = []
    for s in report.behind:
        line = f"• {s.label}: {_plural(s.behind, 'commit')} behind remote"
        if s.modified_count:
            line += " (has local changes — the pull stops if they conflict)"
        lines.append(line)
    for s in report.diverged:
        lines.append(
            f"• {s.label}: diverged ({s.ahead} ahead, {s.behind} behind) — "
            "needs a manual merge or rebase, won't be pulled"
        )
    return lines


def pull_targets(repos, statuses: dict) -> list:
    """Repos a Pull would fast-forward: scanned, behind, not diverged.

    Unscanned repos are left out rather than pulled on spec — Refresh is how
    to find out whether they're behind.
    """
    return [r for r in repos
            if (s := statuses.get(r.path)) and not s.error
            and s.behind > 0 and not s.diverged]


def push_targets(repos, statuses: dict) -> list:
    """Repos a Push would send: scanned, and either strictly ahead of a known
    remote or holding local branches whose commits no remote has yet."""
    return [r for r in repos
            if (s := statuses.get(r.path)) and not s.error
            and ((s.has_remote and s.ahead > 0 and s.behind == 0)
                 or (s.unpushed_branches and not s.no_remote))]


class GitStatusPanel(QWidget):
    # Emitted after a git operation finishes (commit/push/pull) so the toolbar
    # commit meter can refresh without polling.
    commits_changed = Signal()

    def __init__(self, settings: Settings, parent=None):
        super().__init__(parent)
        self.settings = settings
        self._scanner = None
        self._git_worker = None
        self._tile_worker = None
        self._statuses: dict[str, RepoStatus] = {}
        # Pre-launch sync gate: in-flight check/pull/rescan threads (held so
        # they aren't collected mid-run) and the repo paths they cover, so a
        # double-clicked Launch doesn't stack two prompts for one repo.
        self._gate_workers: set = set()
        self._gate_paths: set[str] = set()
        # "Pull & Launch" pulls in flight. They lock Pull/Push like a batch
        # does, so two pulls can't run on the same repo at once.
        self._gate_pulls: set = set()
        # Repos the filters hide. Ticks on hidden cards are kept but ignored,
        # so Pull/Push/Launch only act on ticks you can actually see.
        self._hidden: set[str] = set()
        # A Pull/Push on ticked repos clears the ticks when it finishes, so a
        # stale selection can't silently narrow the next action to nothing.
        self._clear_ticks_when_done = False

        layout = QVBoxLayout(self)
        layout.setSpacing(10)

        # --- Status dashboard ---
        top_row = QHBoxLayout()
        header = QLabel("Repository Status")
        header.setObjectName("sectionHeader")
        top_row.addWidget(header)
        top_row.addStretch()

        self.scan_label = QLabel("")
        self.scan_label.setStyleSheet("color: #6e6e6e; font-size: 11px;")
        top_row.addWidget(self.scan_label)

        self.new_project_btn = QPushButton("New Project")
        self.new_project_btn.setObjectName("launchBtn")
        self.new_project_btn.setToolTip(
            "Create a blank repo and open Claude in it to interview you about "
            "the project, then name, plan, and scaffold it"
        )
        self.new_project_btn.clicked.connect(self._on_new_project)
        top_row.addWidget(self.new_project_btn)

        # The one read-only control: local scan (instant), then a batched
        # GitHub check, then a fetch of just the repos that moved, then a
        # GitHub check for uncloned repos. Everything that changes a repo is
        # down in the action row, so this button is always safe to press.
        self.refresh_btn = QPushButton("Refresh")
        self.refresh_btn.setToolTip(
            "Rescan repos, ask GitHub which ones have new commits, and fetch "
            "only those\nShift+click to fetch every repo")
        self.refresh_btn.clicked.connect(self.refresh)
        top_row.addWidget(self.refresh_btn)
        layout.addLayout(top_row)

        # --- Search filter + sort ---
        filter_row = QHBoxLayout()
        self.search_box = QLineEdit()
        self.search_box.setPlaceholderText("Filter repos...")
        self.search_box.setClearButtonEnabled(True)
        self.search_box.textChanged.connect(self._apply_filters)
        filter_row.addWidget(self.search_box, 1)

        self.sort_combo = QComboBox()
        self.sort_combo.addItem("Name", "name")
        self.sort_combo.addItem("Recently Modified", "date")
        self.sort_combo.addItem("Status (urgent first)", "status")
        self.sort_combo.setFixedWidth(170)
        self.sort_combo.setToolTip(
            "Sort repos by name, latest activity (last commit or uncommitted\n"
            "change, whichever is newer), or status urgency\n"
            f"({URGENCY_TOOLTIP})"
        )
        # Restore saved sort preference
        saved_idx = self.sort_combo.findData(self.settings.repo_sort)
        if saved_idx >= 0:
            self.sort_combo.setCurrentIndex(saved_idx)
        self.sort_combo.currentIndexChanged.connect(self._on_sort_changed)
        filter_row.addWidget(self.sort_combo)
        layout.addLayout(filter_row)

        # --- Tag filter ---
        self.tag_bar_widget = QWidget()
        self.tag_bar = QHBoxLayout(self.tag_bar_widget)
        self.tag_bar.setContentsMargins(0, 0, 0, 0)
        self.tag_bar.setSpacing(4)
        self.tag_buttons: dict[str, QPushButton] = {}
        self.active_tags: set[str] = set()
        layout.addWidget(self.tag_bar_widget)
        self._refresh_tag_bar()

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        # Cards are 52px tall on a 2px-spaced layout, so the visible repo count
        # is height/54. Cap at 10 cards (was 5) and floor at 4 so a short window
        # still shows a usable list instead of collapsing to one or two rows.
        scroll.setMinimumHeight(216)
        scroll.setMaximumHeight(540)

        self.cards_container = QWidget()
        self.cards_layout = QVBoxLayout(self.cards_container)
        self.cards_layout.setSpacing(2)
        self.cards_layout.setContentsMargins(0, 0, 0, 0)
        scroll.setWidget(self.cards_container)
        # Stretch factor so spare vertical space grows the repo list (up to its
        # cap) rather than being absorbed by the log or the trailing stretch.
        layout.addWidget(scroll, 1)

        self.cards: dict[str, RepoStatusCard] = {}

        # --- Quick-select buttons ---
        select_row = QHBoxLayout()
        dirty_btn = QPushButton("Select Dirty")
        dirty_btn.setMinimumWidth(100)
        dirty_btn.clicked.connect(self._select_dirty)
        select_row.addWidget(dirty_btn)

        ahead_btn = QPushButton("Select Ahead")
        ahead_btn.setMinimumWidth(100)
        ahead_btn.clicked.connect(self._select_ahead)
        select_row.addWidget(ahead_btn)

        behind_btn = QPushButton("Select Behind")
        behind_btn.setMinimumWidth(100)
        behind_btn.clicked.connect(self._select_behind)
        select_row.addWidget(behind_btn)

        self.out_of_sync_btn = QPushButton("Out of Sync")
        self.out_of_sync_btn.setMinimumWidth(100)
        self.out_of_sync_btn.setCheckable(True)
        self.out_of_sync_btn.setToolTip(
            "Show only repos that don't match their remote: uncommitted "
            "changes, stashes, unpushed commits on any branch, behind, "
            "diverged, or no remote at all")
        self.out_of_sync_btn.clicked.connect(self._apply_filters)
        select_row.addWidget(self.out_of_sync_btn)

        clear_sel_btn = QPushButton("Clear")
        clear_sel_btn.setMinimumWidth(60)
        clear_sel_btn.setToolTip("Untick every selected repo")
        clear_sel_btn.clicked.connect(self._clear_selection)
        select_row.addWidget(clear_sel_btn)

        select_row.addStretch()
        layout.addLayout(select_row)

        # --- Tiled multi-launch ---
        # The one feature worth keeping from the old Launch tab: open Claude in
        # several repos at once and tile the windows across the work area.
        tile_row = QHBoxLayout()

        tile_row.addWidget(QLabel("Layout:"))
        self.layout_combo = QComboBox()
        for label, key in (("2x2 Grid", "grid_2x2"), ("Vertical", "vertical"),
                           ("Horizontal", "horizontal"), ("Single", "single")):
            self.layout_combo.addItem(label, key)
        idx = self.layout_combo.findData(self.settings.layout)
        if idx >= 0:
            self.layout_combo.setCurrentIndex(idx)
        self.layout_combo.currentIndexChanged.connect(self._save_launch_prefs)
        tile_row.addWidget(self.layout_combo)

        tile_row.addWidget(QLabel("Model:"))
        self.model_combo = QComboBox()
        for label, key in (("Default", "default"), ("Haiku", "haiku"),
                           ("Sonnet", "sonnet"), ("Opus", "opus"),
                           ("Fable", "fable"), ("Local (Qwen)", "local")):
            self.model_combo.addItem(label, key)
        self.model_combo.setItemData(
            self.model_combo.count() - 1,
            "The whole session runs on the local model in Ollama (no cloud "
            "tokens). Set up from the Ollama dot in the toolbar.",
            Qt.ToolTipRole,
        )
        idx = self.model_combo.findData(self.settings.model)
        if idx >= 0:
            self.model_combo.setCurrentIndex(idx)
        self.model_combo.currentIndexChanged.connect(self._save_launch_prefs)
        tile_row.addWidget(self.model_combo)

        self.launch_tiled_btn = QPushButton("Launch Tiled")
        self.launch_tiled_btn.setObjectName("launchBtn")
        self.launch_tiled_btn.setToolTip(
            "Open Claude in every ticked repo and tile the windows"
        )
        self.launch_tiled_btn.setEnabled(False)
        self.launch_tiled_btn.clicked.connect(self._on_launch_tiled)
        tile_row.addWidget(self.launch_tiled_btn)

        tile_row.addStretch()
        layout.addLayout(tile_row)

        # --- Commit section ---
        commit_row = QHBoxLayout()
        self.commit_msg = QLineEdit()
        self.commit_msg.setPlaceholderText("Commit message for all dirty repos...")
        commit_row.addWidget(self.commit_msg, 1)

        self.commit_btn = QPushButton("Commit All Dirty")
        self.commit_btn.setObjectName("commitBtn")
        self.commit_btn.setEnabled(False)  # set in _update_action_buttons()
        self.commit_btn.clicked.connect(self._on_commit)
        commit_row.addWidget(self.commit_btn)

        self.auto_commit_btn = QPushButton("Auto Commit")
        self.auto_commit_btn.setToolTip(
            "Spawn a Sonnet instance per dirty repo to review changes and "
            "create commits autonomously (uses --dangerously-skip-permissions, "
            "does not push)"
        )
        self.auto_commit_btn.setStyleSheet(
            "QPushButton { background: #6e40c9; color: #ffffff; border: none; "
            "border-radius: 4px; padding: 6px 12px; font-weight: bold; }"
            "QPushButton:hover { background: #8b5cf6; }"
            "QPushButton:disabled { background: #3c3c3c; color: #6e6e6e; }"
        )
        self.auto_commit_btn.clicked.connect(self._on_auto_commit)
        commit_row.addWidget(self.auto_commit_btn)
        layout.addLayout(commit_row)

        # --- Pull / Push / Clone row ---
        # Each button names exactly what it will touch: its count is the repos
        # it acts on (ticked ones, if any are ticked), and it's disabled at 0
        # or while a refresh or operation is running. Labels and tooltips are
        # set in _update_action_buttons().
        action_row = QHBoxLayout()

        self.sync_btn = QPushButton("Pull")
        self.sync_btn.setObjectName("syncBtn")
        self.sync_btn.clicked.connect(self._on_sync)
        action_row.addWidget(self.sync_btn)

        self.push_btn = QPushButton("Push")
        self.push_btn.setObjectName("pushBtn")
        self.push_btn.clicked.connect(self._on_push)
        action_row.addWidget(self.push_btn)

        self.clone_btn = QPushButton("Clone")
        self.clone_btn.setObjectName("cloneBtn")
        self.clone_btn.clicked.connect(self._on_clone_missing)
        action_row.addWidget(self.clone_btn)

        self._pending_clones: list[RemoteRepo] = []
        self._last_uncloned: set[str] = set()
        # Refresh pipeline: None when idle, else "local" / "check" / "fetch" /
        # "github". A request that arrives mid-pipeline is queued in _rerun
        # ("local", "full" or "fetch_all") rather than racing the running one.
        self._stage: str | None = None
        self._full_refresh = False
        self._fetch_all = False  # Shift+Refresh: skip the check, fetch all
        self._heads_check: RemoteHeadsThread | None = None
        self._heads_total = 0  # repos the last heads check covered
        self._rerun: str | None = None
        self._busy = False  # a commit/push/pull/clone batch is running

        self.cancel_btn = QPushButton("Cancel")
        self.cancel_btn.setStyleSheet(
            "QPushButton { background: #f44747; color: #ffffff; border: none; font-weight: bold; }"
            "QPushButton:hover { background: #f66; }"
        )
        self.cancel_btn.hide()
        self.cancel_btn.clicked.connect(self._on_cancel)
        action_row.addWidget(self.cancel_btn)

        action_row.addStretch()
        layout.addLayout(action_row)

        # --- Progress ---
        self.progress = QProgressBar()
        self.progress.setMaximumHeight(6)
        self.progress.setTextVisible(False)
        self.progress.setStyleSheet(
            "QProgressBar { background: #3c3c3c; border: none; border-radius: 3px; }"
            "QProgressBar::chunk { background: #007acc; border-radius: 3px; }"
        )
        self.progress.hide()
        layout.addWidget(self.progress)

        # --- Log ---
        self.log = LogOutput()
        # Floor the log so the taller repo list can't squeeze it to nothing.
        self.log.setMinimumHeight(90)
        layout.addWidget(self.log)

        layout.addStretch()

        # Connected once every button _update_action_buttons() touches exists.
        self.commit_msg.textChanged.connect(self._on_msg_changed)

        # Initial scan
        self._build_cards()

    def _build_cards(self):
        # Ticks survive a rebuild (a rescan after Pull, say) for repos that
        # are still listed, so the selection keeps meaning what it did.
        ticked = {p for p, c in self.cards.items() if c.selected}
        # Clear old cards. deleteLater() (not setParent(None)) so they're
        # destroyed instead of lingering as orphaned top-level widgets — an
        # orphaned card can briefly flash as its own "Claude Manager" window.
        for card in self.cards.values():
            card.hide()
            card.deleteLater()
        self.cards.clear()

        for repo in self.settings.repos:
            # Parent to the container up front so the card is never a top-level
            # window, even for the moment before it's added to the layout.
            card = RepoStatusCard(self.cards_container)
            if not repo.exists():
                card.update_status(RepoStatus(
                    path=repo.path, label=repo.label, error="Path not found"))
            else:
                # Last known state until the rescan replaces it, rather than
                # every card flashing back to blank.
                card.update_status(self._statuses.get(repo.path)
                                   or RepoStatus(path=repo.path, label=repo.label))
            # An errored card has a disabled checkbox; re-ticking it would
            # leave a tick the user can't remove.
            card.set_selected(repo.path in ticked
                              and card.select_check.isEnabled(), notify=False)
            card.launch_requested.connect(self._launch_single)
            card.launch_auto_requested.connect(self._launch_single_auto)
            card.agent_heavy_requested.connect(self._launch_agent_heavy)
            card.agent_team_requested.connect(self._launch_agent_team)
            card.selection_changed.connect(self._on_selection_changed)
            self.cards[repo.path] = card
            self.cards_layout.addWidget(card)
        # New cards start visible; re-apply the filters so the list still
        # matches the search box, tags and Out of Sync toggle. Also recounts
        # the selection.
        self._apply_filters()

    def stop_workers(self):
        """Stop any running background threads for a clean shutdown."""
        from src.core.process_launcher import stop_worker
        for attr in ("_scanner", "_heads_check", "_git_worker", "_gh_sync",
                     "_clone_worker", "_auto_commit_worker", "_tile_worker"):
            stop_worker(getattr(self, attr, None))
        for worker in list(self._gate_workers):
            stop_worker(worker)

    # --- Refresh pipeline ------------------------------------------------------
    #
    # refresh(): local scan -> remote-heads check -> fetch of the repos that
    # moved -> uncloned-repo check (the Refresh button). Shift+Refresh skips
    # the heads check and fetches every repo.
    # scan_all(): local scan only — after an operation, where git already
    # knows the result and a network round trip would add nothing.

    def refresh(self):
        shift = bool(QApplication.keyboardModifiers() & Qt.ShiftModifier)
        self._request_scan("fetch_all" if shift else "full")

    def scan_all(self):
        self._request_scan("local")

    @property
    def refreshing(self) -> bool:
        return self._stage is not None

    _SCAN_RANK = {"local": 0, "full": 1, "fetch_all": 2}

    def _request_scan(self, kind: str):
        if self._stage is not None:
            self._rerun = max(kind, self._rerun or "local",
                              key=self._SCAN_RANK.__getitem__)
            return
        self._full_refresh = kind in ("full", "fetch_all")
        self._fetch_all = kind == "fetch_all"
        if self._full_refresh:
            # Re-derived by the GitHub stage; dropping it now means a stale
            # list can't be cloned into a just-switched account's folder.
            self._pending_clones = []
        self._stage = "local"
        self.refresh_btn.setEnabled(False)
        self._update_action_buttons()
        self._prepare_repos()
        self._start_scanner(fetch=False)

    def _prepare_repos(self):
        # New projects get their real name here: their Claude session left it
        # in a marker file, and the folder can only be renamed once that
        # window is closed. Runs before sync_repos so the renamed folder is
        # matched to its updated RepoInfo instead of rediscovered.
        renamed, problems = apply_pending_renames(self.settings.repos)
        for old, new in renamed:
            self.log.log_ok(f"Renamed {Path(old).name} → {Path(new).name}")
        for problem in problems:
            self.log.log_info(problem)
        # Pick up new folders added to github_dir since last load, follow ones
        # renamed outside the app, and drop any that are gone or no longer
        # belong to this account's folder.
        sync = self.settings.sync_repos()
        if renamed or sync.changed:
            self.settings.save()
        if sync.added or sync.foreign or sync.missing or sync.moved:
            self._refresh_tag_bar()
        log_repo_sync(self.log, sync)
        self._build_cards()

    def _start_scanner(self, fetch: bool, only: set[str] | None = None):
        repos = newest_first([r for r in self.settings.repos if r.exists()
                              and (only is None or r.path in only)],
                             self._statuses)
        self._scan_count = 0
        self._scan_total = len(repos)
        self._scan_prefix = "Fetching" if fetch else "Scanning"
        self.scan_label.setText(f"{self._scan_prefix} 0/{self._scan_total}...")
        # Network-bound fetch parallelizes well; local-only scan needs fewer workers
        workers = 16 if fetch else 8
        self._scanner = RepoScannerThread(repos, fetch=fetch, max_workers=workers, parent=self)
        self._scanner.status_updated.connect(self._on_status_updated)
        self._scanner.scan_complete.connect(self._on_scan_complete)
        self._scanner.start()

    def _on_status_updated(self, status: RepoStatus):
        self._scan_count += 1
        self.scan_label.setText(
            f"{self._scan_prefix} {self._scan_count}/{self._scan_total}..."
        )
        prev = self._statuses.get(status.path)
        if status.error and prev is not None and not prev.error:
            # Usually a git call that timed out under load. Painting it would
            # untick and lock the card, so keep the last good state; a repo
            # that's really broken shows its error from a fresh start.
            self.log.log_err(f"Couldn't scan {status.label} ({status.error}) "
                             "— showing its last known state")
            return
        self._statuses[status.path] = status
        if status.path in self.cards:
            self.cards[status.path].update_status(status)

    def _on_scan_complete(self):
        self._scanner = None
        self._reorder_cards()
        # Statuses moved, so the Out of Sync filter may now match different
        # repos.
        self._apply_filters()
        if self._stage == "local" and self._full_refresh:
            if self._fetch_all:
                self._stage = "fetch"
                self._start_scanner(fetch=True)
            else:
                self._start_heads_check()
            return
        if self._stage == "fetch":
            failed = [s for s in self._statuses.values()
                      if s.fetch_error and s.path in self.cards]
            if failed:
                labels = ", ".join(sorted(s.label for s in failed))
                self.log.log_err(
                    f"Fetch failed for {len(failed)} repo(s): {labels} "
                    "— their ahead/behind is from the last good fetch"
                )
                # GitHub answers "not found" for a private repo fetched with
                # another account's token, so a wall of them means the wrong
                # identity, not missing repos.
                not_found = sum("Repository not found" in s.fetch_error
                                for s in failed)
                if not_found >= 3:
                    self.log.log_err(
                        f"{not_found} fetches got \"Repository not found\" — "
                        "likely authenticating as the wrong GitHub account. "
                        "Check that `gh auth status` lists this workspace's "
                        "account."
                    )
            self._stage = "github"
            self._start_github_check()
            return
        self._finish_refresh()

    def _start_heads_check(self):
        """Ask GitHub, in a few batched queries, which repos have moved."""
        self._stage = "check"
        repos = [r for r in self.settings.repos if r.exists()]
        # A repo with no status yet (its scan failed) has nothing to compare,
        # so it reads as unknown and is fetched.
        statuses = [self._statuses.get(r.path)
                    or RepoStatus(path=r.path, label=r.label) for r in repos]
        self._heads_total = len(statuses)
        self.scan_label.setText("Checking remotes...")
        self._heads_check = RemoteHeadsThread(statuses, parent=self)
        self._heads_check.checked.connect(self._on_heads_checked)
        self._heads_check.start()

    def _on_heads_checked(self, paths: list, errors: list):
        self._heads_check = None
        for err in errors:
            self.log.log_info(f"Quick check couldn't ask GitHub ({err}) "
                              "— fetching those repos instead")
        if not paths:
            self.log.log_ok(f"All {_plural(self._heads_total, 'repo')} "
                            "match GitHub — nothing to fetch")
            self._stage = "github"
            self._start_github_check()
            return
        self.log.log_info(f"Fetching {len(paths)} of "
                          f"{_plural(self._heads_total, 'repo')} "
                          "(changed on the remote, or not checkable on GitHub)")
        self._stage = "fetch"
        self._start_scanner(fetch=True, only=set(paths))

    def _finish_refresh(self):
        self._stage = None
        self.scan_label.setText("")
        self.refresh_btn.setEnabled(not self._busy)
        self._update_action_buttons()
        rerun, self._rerun = self._rerun, None
        if rerun:
            self._request_scan(rerun)

    def _refresh_tag_bar(self):
        for btn in self.tag_buttons.values():
            btn.setParent(None)
        self.tag_buttons.clear()
        while self.tag_bar.count():
            item = self.tag_bar.takeAt(0)
            if item.widget():
                item.widget().setParent(None)

        all_tags = self.settings.get_all_tags()
        # A tag that no repo carries any more can't stay an invisible filter.
        self.active_tags &= set(all_tags)
        if not all_tags:
            self.tag_bar_widget.hide()
            return
        self.tag_bar_widget.show()

        for tag in all_tags:
            btn = QPushButton(tag)
            btn.setCursor(Qt.PointingHandCursor)
            btn.setStyleSheet(self._tag_style(tag in self.active_tags))
            btn.clicked.connect(lambda checked, t=tag: self._toggle_tag(t))
            self.tag_bar.addWidget(btn)
            self.tag_buttons[tag] = btn

        clear_btn = QPushButton("Clear")
        clear_btn.setCursor(Qt.PointingHandCursor)
        clear_btn.setStyleSheet(
            "QPushButton { background: transparent; color: #6e6e6e; border: none; "
            "font-size: 11px; padding: 3px 6px; }"
            "QPushButton:hover { color: #cccccc; }"
        )
        clear_btn.clicked.connect(self._clear_tags)
        self.tag_bar.addWidget(clear_btn)
        self.tag_bar.addStretch()

    @staticmethod
    def _tag_style(active: bool) -> str:
        if active:
            return (
                "QPushButton { background: #007acc; color: #ffffff; "
                "border-radius: 10px; padding: 3px 10px; font-size: 11px; border: none; }"
                "QPushButton:hover { background: #1a8ad4; }"
            )
        return (
            "QPushButton { background: #3c3c3c; color: #cccccc; "
            "border-radius: 10px; padding: 3px 10px; font-size: 11px; border: none; }"
            "QPushButton:hover { background: #474747; }"
        )

    def _toggle_tag(self, tag: str):
        if tag in self.active_tags:
            self.active_tags.discard(tag)
        else:
            self.active_tags.add(tag)
        if tag in self.tag_buttons:
            self.tag_buttons[tag].setStyleSheet(
                self._tag_style(tag in self.active_tags)
            )
        self._apply_filters()

    def _clear_tags(self):
        self.active_tags.clear()
        for tag, btn in self.tag_buttons.items():
            btn.setStyleSheet(self._tag_style(False))
        self._apply_filters()

    def _apply_filters(self):
        query = self.search_box.text().strip().lower()
        filter_sync = self.out_of_sync_btn.isChecked()
        for path, card in self.cards.items():
            repo = next((r for r in self.settings.repos if r.path == path), None)
            matches_search = not query or (repo and query in repo.label.lower())
            matches_tags = not self.active_tags or (
                repo and bool(set(repo.tags) & self.active_tags)
            )
            if filter_sync:
                s = self._statuses.get(path)
                matches_sync = s is not None and not s.matches_remote
            else:
                matches_sync = True
            shown = bool(matches_search and matches_tags and matches_sync)
            card.setVisible(shown)
            if shown:
                self._hidden.discard(path)
            else:
                self._hidden.add(path)
        self._hidden &= set(self.cards)
        # Hiding or showing a ticked card changes what the actions act on.
        self._on_selection_changed()

    def _filtering(self) -> bool:
        return bool(self._hidden)

    def _on_sort_changed(self):
        self.settings.repo_sort = self.sort_combo.currentData()
        self.settings.save()
        self._reorder_cards()

    def _reorder_cards(self):
        sort_key = self.sort_combo.currentData()
        paths = list(self.cards.keys())
        if sort_key == "date":
            # Newest commit or uncommitted change first; unknown (0) goes last
            paths.sort(
                key=lambda p: self._statuses[p].last_activity_ts
                if p in self._statuses else 0,
                reverse=True,
            )
        elif sort_key == "status":
            # Sort by urgency: lower rank = more serious, alphabetical tiebreaker.
            paths.sort(key=self._seriousness)
        else:
            # Sort alphabetically by label
            paths.sort(
                key=lambda p: self._statuses[p].label.lower()
                if p in self._statuses else p.lower()
            )
        for i, path in enumerate(paths):
            card = self.cards[path]
            self.cards_layout.removeWidget(card)
            self.cards_layout.insertWidget(i, card)

    def _seriousness(self, path: str) -> tuple[int, str]:
        """Lower rank = more serious, alphabetical tiebreaker. Status sort key."""
        s = self._statuses.get(path)
        if s is None:
            return (UNSCANNED_RANK, path.lower())
        return (_urgency_rank(s), (s.label or path).lower())

    # --- Card selection -------------------------------------------------------

    def _set_selection(self, matches) -> list[str]:
        """Tick every shown card whose status satisfies `matches`, untick the rest.

        Returns the labels of the ticked repos. Unscanned repos have no status
        and are treated as non-matching; cards the filters hide are never
        ticked, so a selection is always something you can see.
        """
        picked = []
        for path, card in self.cards.items():
            status = self._statuses.get(path)
            hit = (path not in self._hidden and bool(status)
                   and not status.error and matches(status))
            card.set_selected(hit, notify=False)
            if hit:
                picked.append(status.label)
        self._on_selection_changed()
        return picked

    def _clear_selection(self):
        self._set_selection(lambda s: False)

    def _select_by(self, matches, found_msg: str, empty_msg: str):
        picked = self._set_selection(matches)
        if picked:
            self.log.log_info(f"{found_msg} ({len(picked)}): {', '.join(picked)}")
        else:
            self.log.log_info(empty_msg + (" among the repos shown"
                                           if self._filtering() else ""))

    def _select_dirty(self):
        self._select_by(lambda s: s.dirty, "Selected dirty", "All repos are clean")

    def _select_ahead(self):
        self._select_by(lambda s: s.ahead > 0 or bool(s.unpushed_branches),
                        "Selected ahead or with unpushed branches",
                        "No repos have commits the remote is missing")

    def _select_behind(self):
        self._select_by(lambda s: s.behind > 0, "Selected behind",
                        "All repos are up to date with remote")

    def _selected_repos(self) -> list[RepoInfo]:
        """Ticked repos on cards the filters currently show."""
        paths = {p for p, card in self.cards.items()
                 if card.selected and p not in self._hidden}
        return [r for r in self.settings.repos if r.path in paths and r.exists()]

    def _on_selection_changed(self):
        count = len(self._selected_repos())
        self.launch_tiled_btn.setEnabled(count > 0 and not self._busy)
        self.launch_tiled_btn.setText(
            f"Launch Tiled ({count})" if count else "Launch Tiled"
        )
        self._update_action_buttons()

    @property
    def _idle(self) -> bool:
        """Nothing is running that the action buttons could collide with.

        Counts are only trustworthy once a scan has finished; mid-refresh
        they'd be a mix of old and new state (that's how a Pull once took
        59 repos — every unscanned one counted as possibly behind).
        """
        return not (self._busy or self.refreshing or self._gate_pulls)

    def _action_scope(self) -> tuple[list[RepoInfo], bool]:
        """Repos Pull/Push consider: the ticked ones if any, else all."""
        ticked = self._selected_repos()
        if ticked:
            return ticked, True
        return [r for r in self.settings.repos if r.exists()], False

    def _update_action_buttons(self):
        """Relabel Pull/Push/Clone with what they'd act on right now."""
        scope, ticked = self._action_scope()
        pull = pull_targets(scope, self._statuses)
        push = push_targets(scope, self._statuses)
        idle = self._idle
        self.commit_btn.setEnabled(idle and bool(self.commit_msg.text().strip()))
        where = "ticked repos" if ticked else "repos"
        for btn, verb, targets, tip in (
            (self.sync_btn, "Pull", pull,
             f"Fetch and fast-forward the {where} that are behind. Never "
             "overwrites local work; diverged repos are skipped."),
            (self.push_btn, "Push", push,
             f"Push the {where} that are ahead, and every local branch with "
             "commits no remote has yet (new branches get an upstream). "
             "Never forces; a branch that is behind is skipped — pull or "
             "resolve those first."),
        ):
            btn.setText(f"{verb} ({len(targets)})" if targets else verb)
            btn.setEnabled(idle and bool(targets))
            names = ", ".join(r.label for r in targets[:12])
            more = f" +{len(targets) - 12} more" if len(targets) > 12 else ""
            btn.setToolTip(tip + (f"\n\n{names}{more}" if targets else ""))
        n = len(self._pending_clones)
        self.clone_btn.setText(f"Clone ({n})" if n else "Clone")
        self.clone_btn.setEnabled(idle and n > 0)
        names = ", ".join(r.name for r in self._pending_clones[:12])
        self.clone_btn.setToolTip(
            "Clone the repos on your GitHub account (in a · shared view: repos "
            "shared with you) that aren't in this folder yet. Refresh checks."
            + (f"\n\n{names}" if n else "")
        )

    def _save_launch_prefs(self):
        self.settings.layout = self.layout_combo.currentData()
        self.settings.model = self.model_combo.currentData()
        self.settings.save()

    def _on_launch_tiled(self):
        repos = self._selected_repos()
        if not repos:
            self.log.log_info("No repos selected")
            return
        self._save_launch_prefs()

        layout_key = self.layout_combo.currentData()
        # The grid only has four cells; more windows than that would stack
        # invisibly on top of each other, so say so rather than silently drop.
        if layout_key == "grid_2x2" and len(repos) > 4:
            self.log.log_info(
                f"2x2 grid fits 4 windows — tiling the first 4 of {len(repos)}, "
                "the rest open untiled"
            )

        self.launch_tiled_btn.setEnabled(False)
        self._gate_launch(
            repos, lambda: self._start_tiled(repos, layout_key),
            on_cancel=self._on_selection_changed,
        )

    def _start_tiled(self, repos, layout_key: str):
        self.log.log_info(f"Launching {len(repos)} tiled instance(s)...")
        self.launch_tiled_btn.setEnabled(False)
        model = self.model_combo.currentData()
        local = model == "local"
        self._tile_worker = LaunchWorker(
            repos=repos,
            layout=layout_key,
            count=len(repos),
            permission_mode="default",
            model="default" if local else model,
            backend="local" if local else "cloud",
            local_model=(self.settings.local_model or "qwen3.8:27b") if local else "",
            # Same directory guardrail the per-card launches inject, as system
            # context so the session doesn't open on a task-less user turn.
            system_prompt=self._guardrail_multi(repos),
            use_worktree=False,
            session_mode="new",
            parent=self,
        )
        self._tile_worker.status.connect(self.log.log_info)
        self._tile_worker.finished_ok.connect(self._on_tiled_done)
        self._tile_worker.finished_err.connect(self._on_tiled_err)
        self._tile_worker.start()

    def _guardrail_multi(self, repos) -> str:
        """Guardrail text shared by a tiled batch.

        LaunchWorker sends one prompt to every window, so this names the common
        parent rather than a single repo path.
        """
        return (
            "You are working in the project rooted at the directory this "
            "session opened in. All new files, edits, and code generation MUST "
            "stay within that project directory. Do not create or modify files "
            "outside of it."
        )

    def _on_tiled_done(self):
        self.log.log_ok("Tiled instances launched")
        self._tile_worker = None
        self._on_selection_changed()

    def _on_tiled_err(self, msg: str):
        self.log.log_err(msg)
        self._tile_worker = None
        self._on_selection_changed()

    def _set_buttons_enabled(self, enabled: bool):
        self._busy = not enabled
        self.auto_commit_btn.setEnabled(enabled)
        self.refresh_btn.setEnabled(enabled and not self.refreshing)
        self.cancel_btn.setVisible(not enabled)
        # Launch Tiled and Commit/Pull/Push/Clone defer to selection and scan
        # state.
        self._on_selection_changed()

    def _start_operation(self, operation: str, repos, message: str = ""):
        if not repos:
            self.log.log_info(f"No repos to {operation}")
            return

        self._set_buttons_enabled(False)
        self.progress.setRange(0, len(repos))
        self.progress.setValue(0)
        self.progress.show()
        self._op_count = 0

        self._git_worker = GitWorker(operation, repos, message, parent=self)
        self._git_worker.repo_done.connect(self._on_repo_done)
        self._git_worker.all_done.connect(self._on_all_done)
        self._git_worker.start()

    def _on_repo_done(self, label: str, operation: str, success: bool, output: str):
        self._op_count += 1
        self.progress.setValue(self._op_count)
        self._on_repo_done_log(label, operation, success, output)

    def _on_repo_done_log(self, label: str, operation: str, success: bool,
                          output: str):
        short = output.split("\n")[0][:120] if output else ""
        if success:
            self.log.log_ok(f"[{operation}] {label}: {short}")
        else:
            self.log.log_err(f"[{operation}] {label}: {short}")

    def _on_cancel(self):
        if self._git_worker:
            self._git_worker.cancel()
            self.log.log_info("Cancelling...")

    def _on_all_done(self):
        if self._clear_ticks_when_done:
            self._clear_ticks_when_done = False
            self._clear_selection()
        self._set_buttons_enabled(True)
        self.progress.hide()
        self._git_worker = None
        self.commits_changed.emit()
        # Re-scan to update cards
        self.scan_all()

    def _on_msg_changed(self, text: str):
        has_text = bool(text.strip())
        self._update_action_buttons()
        if has_text:
            self.commit_msg.setStyleSheet("")
        else:
            self.commit_msg.setStyleSheet("border-color: #f44747;")

    def _on_commit(self):
        if not self._idle:
            return  # Ctrl+Enter reaches here even while the button is disabled
        msg = self.commit_msg.text().strip()
        if not msg:
            self.commit_msg.setStyleSheet("border-color: #f44747;")
            self.commit_msg.setFocus()
            return
        # Only commit dirty repos
        dirty = [r for r in self.settings.repos
                 if r.path in self._statuses and self._statuses[r.path].dirty]
        if not dirty:
            self.log.log_info("All repos are clean, nothing to commit")
            return

        # Show confirmation dialog with diff stats
        dlg = CommitConfirmDialog(dirty, msg, parent=self)
        if not dlg.exec():
            self.log.log_info("Commit cancelled")
            return

        self.log.log_info(f"Committing {len(dirty)} dirty repos...")
        self._start_operation("commit", dirty, msg)

    def _log_diverged(self, scope):
        diverged = [r.label for r in scope
                    if (s := self._statuses.get(r.path)) and s.diverged]
        if diverged:
            self.log.log_info(
                f"Skipping diverged ({len(diverged)}) — needs a manual merge "
                f"or rebase: {', '.join(diverged)}"
            )

    def _on_push(self):
        scope, ticked = self._action_scope()
        pushable = push_targets(scope, self._statuses)
        if not pushable or not self._idle:
            return  # button is disabled then; guards a stale click
        self._log_diverged(scope)
        names = ", ".join(r.label for r in pushable)
        self.log.log_info(f"Pushing {len(pushable)} repo(s): {names}")
        self._clear_ticks_when_done = ticked
        self._start_operation("push", pushable)

    def _on_sync(self):
        scope, ticked = self._action_scope()
        pullable = pull_targets(scope, self._statuses)
        if not pullable or not self._idle:
            return  # button is disabled then; guards a stale click
        self._log_diverged(scope)
        names = ", ".join(r.label for r in pullable)
        self.log.log_info(f"Pulling {len(pullable)} repo(s): {names}")
        self._clear_ticks_when_done = ticked
        self._start_operation("fetch_pull", pullable)

    def _start_github_check(self):
        """Last Refresh stage: query GitHub for repos not cloned locally."""
        # The shared workspace looks for repos shared with this user instead.
        acct = self.settings.active()
        collaborator = acct is not None and acct.shared
        if not self.settings.github_dir:
            # No folder to compare against or clone into.
            self._finish_refresh()
            return
        self.scan_label.setText("Checking GitHub...")

        # Collect local repo folder names
        github_dir = Path(self.settings.github_dir)
        local_names = set()
        if github_dir.is_dir():
            for child in github_dir.iterdir():
                if child.is_dir():
                    local_names.add(child.name)

        self._gh_sync = GitHubSyncThread(
            local_names, collaborator=collaborator, parent=self,
        )
        self._gh_sync.owned_shared.connect(self._on_owned_shared)
        self._gh_sync.finished.connect(self._on_github_sync_done)
        self._gh_sync.start()

    def _on_owned_shared(self, names: list):
        """Show the account's own repos that it shares with others here too."""
        change = self.settings.link_owned_shared(names)
        if change is None:
            return
        self.settings.save()
        added, removed = change
        if added:
            self.log.log_info(
                f"Showing {_plural(len(added), 'repo')} you share with others: "
                + ", ".join(r.label for r in added))
            # New cards have no status yet; scan once this Refresh ends.
            self._rerun = self._rerun or "local"
        if removed:
            self.log.log_info(
                "No longer shared, hidden here: "
                + ", ".join(r.label for r in removed))
        if added or removed:
            self._refresh_tag_bar()
            self._build_cards()

    def _on_github_sync_done(self, missing: list, errors: list):
        self._gh_sync = None
        for e in errors:
            self.log.log_err(f"GitHub check: {e}")
        if not errors:
            # Log only when the list changes, so every Refresh doesn't repeat it.
            if {r.name for r in missing} != self._last_uncloned:
                if missing:
                    names = ", ".join(r.name for r in missing)
                    self.log.log_info(
                        f"On GitHub but not cloned here ({len(missing)}): {names}")
                self._last_uncloned = {r.name for r in missing}
            self._pending_clones = missing
        self._finish_refresh()

    def _on_clone_missing(self):
        if not self._pending_clones:
            return

        github_dir = self.settings.github_dir
        clone_list = [
            (r.name, r.clone_url, str(Path(github_dir) / r.name))
            for r in self._pending_clones
        ]
        self._pending_clones = []
        self._last_uncloned = set()
        self.log.log_info(f"Cloning {len(clone_list)} repo(s)...")

        self._set_buttons_enabled(False)
        self.progress.setRange(0, len(clone_list))
        self.progress.setValue(0)
        self.progress.show()
        self._clone_count = 0

        self._clone_worker = CloneWorker(clone_list, parent=self)
        self._clone_worker.repo_done.connect(self._on_clone_repo_done)
        self._clone_worker.all_done.connect(self._on_clone_all_done)
        self._clone_worker.start()

    def _on_clone_repo_done(self, name: str, success: bool, output: str):
        self._clone_count += 1
        self.progress.setValue(self._clone_count)
        short = output.split("\n")[0][:120] if output else ""
        if success:
            self.log.log_ok(f"[clone] {name}: {short}")
            # Auto-register in settings
            dest = str(Path(self.settings.github_dir) / name)
            if not any(r.path == dest for r in self.settings.repos):
                self.settings.repos.append(RepoInfo(path=dest, label=name))
                self.settings.save()
        else:
            self.log.log_err(f"[clone] {name}: {short}")

    def _on_clone_all_done(self):
        self._set_buttons_enabled(True)
        self.progress.hide()
        self._clone_worker = None
        self._build_cards()
        self.scan_all()

    def _on_new_project(self):
        """Create a blank repo and open Claude in it to interview and kick off.

        The interview happens inside the Claude session (AskUserQuestion
        rounds), not in a form here, so it can adapt to each answer.
        """
        idea, ok = QInputDialog.getText(
            self, "New Project",
            "What do you want to build? (optional; Claude will interview "
            "you either way)",
        )
        if not ok:
            return
        try:
            path = create_blank_repo(self.settings.github_dir)
        except Exception as e:
            self.log.log_err(f"Couldn't create the project folder: {e}")
            return
        label = Path(path).name
        self.settings.repos.append(RepoInfo(path=path, label=label))
        self.settings.save()
        self.log.log_ok(f"Created {label}; Claude will name it during kickoff")
        self.scan_all()

        uid = uuid.uuid4().hex[:8]
        escaped = self._escape_prompt(
            self._guardrail(path) + " " + new_project_prompt(label, idea)
        )
        # acceptEdits: scaffolding writes many files into an empty repo, so
        # edits go through unprompted while shell commands (gh repo create,
        # installs) still ask. Straight to _spawn_now: a fresh `git init` has
        # no remote, so there's nothing for the sync gate to check.
        self._spawn_now(
            f"Claude-{label}-{uid}", path,
            f'claude --permission-mode acceptEdits "{escaped}"',
            "new project", label,
        )

    def _launch_single(self, repo_path: str):
        """Launch a single Claude instance scoped to the given repo."""
        self._launch_repo(repo_path, auto=False)

    def _launch_single_auto(self, repo_path: str):
        """Launch with --dangerously-skip-permissions for unattended use."""
        self._launch_repo(repo_path, auto=True)

    @staticmethod
    def _guardrail(repo_path: str) -> str:
        return (
            f"You are working in the project at {repo_path}. "
            "All new files, edits, and code generation MUST stay within this "
            "project directory. Do not create or modify files outside of it."
        )

    _escape_prompt = staticmethod(escape_prompt)

    def _spawn_claude_window(self, title: str, cwd: str, claude_cmd: str,
                             mode: str, repo_label: str):
        """Open a new Windows Terminal window running claude_cmd via cmd.exe /k.

        Every single-repo launch funnels through here (including the Projects
        tab's Generate Plan), so this is where the remote-sync gate sits.
        """
        repo = next((r for r in self.settings.repos if r.path == cwd),
                    RepoInfo(path=cwd, label=repo_label))
        self._gate_launch(
            [repo],
            lambda: self._spawn_now(title, cwd, claude_cmd, mode, repo_label),
        )

    def _spawn_now(self, title: str, cwd: str, claude_cmd: str,
                   mode: str, repo_label: str):
        try:
            subprocess.Popen(build_wt_command(title, cwd, claude_cmd))
            self.log.log_ok(f"Launched Claude ({mode}) in {repo_label}")
        except Exception as e:
            self.log.log_err(f"Failed to launch: {e}")

    # --- Pre-launch remote-sync gate ---
    #
    # Every launch fetches first so an agent never starts on a stale checkout
    # without the user knowing. The cached card status isn't trusted here: it
    # reflects whenever Fetch was last pressed, which may be hours ago.
    #
    # Gate state rides on the worker objects and slots read it back through
    # self.sender(): bound-method slots on this QObject are guaranteed to run
    # on the GUI thread, which the dialogs below require.

    def _gate_launch(self, repos, launch, on_cancel=None):
        """Fetch repos; launch() if in sync, otherwise prompt to pull first."""
        busy = [r.label for r in repos if r.path in self._gate_paths]
        if busy:
            self.log.log_info(
                f"Already checking {', '.join(busy)} against remote — "
                "answer that prompt first"
            )
            if on_cancel:
                on_cancel()
            return
        what = repos[0].label if len(repos) == 1 else f"{len(repos)} repos"
        self.log.log_info(f"Checking {what} against remote...")
        worker = SyncCheckThread(list(repos), parent=self)
        self._track_gate(worker, {r.path for r in repos}, launch, on_cancel)
        worker.checked.connect(self._on_gate_checked)
        worker.start()

    def _track_gate(self, worker, paths, launch, on_cancel):
        worker.gate_paths = paths
        worker.gate_launch = launch
        worker.gate_cancel = on_cancel
        self._gate_paths |= paths
        self._gate_workers.add(worker)

    def _finish_gate(self, worker, go: bool):
        self._gate_workers.discard(worker)
        self._gate_paths -= worker.gate_paths
        if go:
            worker.gate_launch()
        else:
            self.log.log_info("Launch cancelled")
            if worker.gate_cancel:
                worker.gate_cancel()

    def _apply_gate_status(self, status: RepoStatus):
        # A failed fetch sets status.error, which would paint the card red over
        # an otherwise fine local scan — leave the card on its last good state.
        if status.error:
            return
        self._statuses[status.path] = status
        if status.path in self.cards:
            self.cards[status.path].update_status(status)
        self._update_action_buttons()

    def _on_gate_checked(self, statuses: list):
        worker = self.sender()
        for s in statuses:
            self._apply_gate_status(s)
        report = classify_sync(statuses)
        # Group by cause so an offline tiled batch logs one line, not eight.
        by_error: dict[str, list[str]] = {}
        for s in report.unchecked:
            by_error.setdefault(s.error, []).append(s.label)
        for error, labels in by_error.items():
            self.log.log_err(
                f"Couldn't verify {', '.join(labels)} against remote "
                f"({error}) — launching on local state"
            )
        if not report.needs_prompt:
            self._finish_gate(worker, go=True)
            return

        choice = self._ask_sync(report)
        if choice != "pull":
            self._finish_gate(worker, go=(choice == "launch"))
            return

        # Hand the gate over to a pull worker; the check worker is done.
        self._gate_workers.discard(worker)
        names = ", ".join(s.label for s in report.behind)
        self.log.log_info(f"Pulling {names} (fast-forward only)...")
        puller = GitWorker("pull", report.behind, parent=self)
        puller.failures = []
        self._track_gate(puller, worker.gate_paths,
                         worker.gate_launch, worker.gate_cancel)
        puller.repo_done.connect(self._on_gate_pull_repo)
        puller.all_done.connect(self._on_gate_pulled)
        self._gate_pulls.add(puller)
        self._update_action_buttons()
        puller.start()

    def _ask_sync(self, report: SyncReport) -> str:
        """Prompt for an out-of-sync launch. Returns 'pull', 'launch' or 'cancel'."""
        count = len(report.behind) + len(report.diverged)
        box = QMessageBox(self)
        box.setWindowTitle("Out of sync with remote")
        box.setIcon(QMessageBox.Warning)
        box.setText(
            "This repo is out of sync with its remote." if count == 1
            else f"{count} repos are out of sync with their remotes."
        )
        box.setInformativeText("\n".join(sync_prompt_lines(report)))
        pull_btn = None
        if report.behind:
            pull_btn = box.addButton("Pull && Launch", QMessageBox.AcceptRole)
        launch_btn = box.addButton("Launch Anyway", QMessageBox.DestructiveRole)
        cancel_btn = box.addButton(QMessageBox.Cancel)
        box.setDefaultButton(pull_btn or launch_btn)
        box.setEscapeButton(cancel_btn)
        box.exec()
        clicked = box.clickedButton()
        if pull_btn is not None and clicked is pull_btn:
            return "pull"
        if clicked is launch_btn:
            return "launch"
        return "cancel"

    def _on_gate_pull_repo(self, label: str, operation: str, success: bool,
                           output: str):
        self._on_repo_done_log(label, operation, success, output)
        if not success:
            self.sender().failures.append(label)

    def _on_gate_pulled(self):
        puller = self.sender()
        self._gate_pulls.discard(puller)
        self._update_action_buttons()
        # Refresh the pulled repos' cards in the background; the launch below
        # doesn't wait on it.
        rescan = RepoScannerThread(list(puller.repos), parent=self)
        rescan.status_updated.connect(self._apply_gate_status)
        rescan.scan_complete.connect(self._on_gate_rescanned)
        self._gate_workers.add(rescan)
        rescan.start()

        if not puller.failures:
            self._finish_gate(puller, go=True)
            return
        answer = QMessageBox.question(
            self, "Pull failed",
            f"Pull failed for {', '.join(puller.failures)} (details in the "
            "log). Launch anyway on the current local state?",
            QMessageBox.Yes | QMessageBox.Cancel, QMessageBox.Cancel,
        )
        self._finish_gate(puller, go=(answer == QMessageBox.Yes))

    def _on_gate_rescanned(self):
        self._gate_workers.discard(self.sender())

    def _launch_agent_heavy(self, repo_path: str):
        """Launch an auto-scaling multi-agent session against the repo.

        Loads the Haiku->Sonnet->Opus->Fable subagent ladder via --add-dir (session-
        scoped; nothing written to the repo) and primes the orchestrator with
        the sizing policy so it delegates each task to the cheapest tier that
        fits. The per-tier models are pinned in the ladder, so routing is
        enforced rather than merely suggested in prose.
        """
        repo = next((r for r in self.settings.repos if r.path == repo_path), None)
        if not repo:
            self.log.log_err(f"Repo not found: {repo_path}")
            return

        try:
            ladder_root = ensure_ladder()
        except Exception as e:
            self.log.log_err(f"Failed to prepare agent ladder: {e}")
            return

        uid = uuid.uuid4().hex[:8]
        escaped = self._escape_prompt(self._guardrail(repo.path) + " " + SIZING_POLICY)
        # The policy rides in the system prompt rather than the first user turn
        # so it survives context compaction in long sessions, and the
        # orchestrator itself is pinned to the top tier — sizing decisions are
        # the one place a cheap default model would hurt the most.
        # Kickoff makes the mode visible and self-verifying on launch. It sits
        # BEFORE --add-dir: that flag is variadic, so a positional argument
        # directly after it is silently consumed as an extra directory.
        kickoff = (
            "Confirm Agent Heavy mode: list your six ladder subagents with "
            "their models, one line each, then wait for my task."
        )
        claude_cmd = (
            f'claude "{kickoff}" --dangerously-skip-permissions --model opus '
            f'--add-dir "{ladder_root}" --append-system-prompt "{escaped}"'
        )
        self._spawn_claude_window(
            f"Claude-{repo.label}-agents-{uid}", repo.path, claude_cmd,
            "Agent Heavy", repo.label)

    def _launch_agent_team(self, repo_path: str):
        """Launch an Agent Teams lead session against the repo.

        The parallelism-first alternative to Agent Heavy: instead of cheap
        subagent tiers inside one session, the lead spawns full parallel
        Claude sessions (teammates) that coordinate through a shared task
        list. Fastest wall-clock on big divisible work, at much higher token
        cost. The ladder is still loaded so its agent definitions can serve
        as teammate templates. Agent Teams is experimental, gated behind
        CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS.
        """
        repo = next((r for r in self.settings.repos if r.path == repo_path), None)
        if not repo:
            self.log.log_err(f"Repo not found: {repo_path}")
            return

        try:
            ladder_root = ensure_ladder()
        except Exception as e:
            self.log.log_err(f"Failed to prepare agent ladder: {e}")
            return

        uid = uuid.uuid4().hex[:8]
        escaped = self._escape_prompt(self._guardrail(repo.path) + " " + TEAM_POLICY)
        # The experimental gate is set inside the launched shell (not via
        # Popen env) because wt.exe may hand the tab off to an existing
        # terminal broker process, which would drop inherited environment.
        # Kickoff before --add-dir for the same variadic-consumption reason as
        # in _launch_agent_heavy.
        kickoff = (
            "Confirm Agent Team mode: state whether teammate spawning (Agent "
            "Teams) is available in this session and list the ladder agent "
            "definitions usable as teammate templates, then wait for my task."
        )
        claude_cmd = (
            f'set CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS=1&& '
            f'claude "{kickoff}" --dangerously-skip-permissions --model opus '
            f'--add-dir "{ladder_root}" --append-system-prompt "{escaped}"'
        )
        self._spawn_claude_window(
            f"Claude-{repo.label}-team-{uid}", repo.path, claude_cmd,
            "Agent Team", repo.label)

    def _launch_repo(self, repo_path: str, auto: bool):
        repo = next((r for r in self.settings.repos if r.path == repo_path), None)
        if not repo:
            self.log.log_err(f"Repo not found: {repo_path}")
            return

        uid = uuid.uuid4().hex[:8]
        # The guardrail goes in as system context, not as the first prompt: a
        # task-less first user turn makes the model invent a question in the
        # user's voice, which later turns then treat as real.
        escaped = self._escape_prompt(self._guardrail(repo.path))
        flags = " --dangerously-skip-permissions" if auto else ""
        claude_cmd = f'claude{flags} --append-system-prompt "{escaped}"'
        self._spawn_claude_window(
            f"Claude-{repo.label}-{uid}", repo.path, claude_cmd,
            "Auto" if auto else "standard", repo.label)

    def _on_auto_commit(self):
        dirty = [r for r in self.settings.repos
                 if r.path in self._statuses and self._statuses[r.path].dirty]
        if not dirty:
            self.log.log_info("All repos are clean, nothing to auto-commit")
            return

        names = "\n".join(f"  • {r.label}" for r in dirty)
        confirm = QMessageBox(self)
        confirm.setWindowTitle("Auto Commit")
        confirm.setIcon(QMessageBox.Question)
        confirm.setText(
            f"Spawn {len(dirty)} Sonnet instance(s) to auto-commit dirty repos?"
        )
        confirm.setInformativeText(
            f"Each window runs Claude with --dangerously-skip-permissions and "
            f"is told to review changes and create commits (no push).\n\n{names}"
        )
        confirm.setStandardButtons(QMessageBox.Yes | QMessageBox.Cancel)
        confirm.setDefaultButton(QMessageBox.Cancel)
        if confirm.exec() != QMessageBox.Yes:
            self.log.log_info("Auto commit cancelled")
            return

        # Pick a layout that fits the count
        count = len(dirty)
        if count <= 4:
            layout_key = "grid_2x2"
        elif count <= 8:
            layout_key = "vertical"
        else:
            layout_key = "single"

        self._gate_launch(dirty, lambda: self._start_auto_commit(dirty, layout_key))

    def _start_auto_commit(self, dirty, layout_key: str):
        count = len(dirty)
        self.log.log_info(f"Auto-committing {count} repo(s) via Sonnet...")
        self._auto_commit_worker = LaunchWorker(
            repos=dirty,
            layout=layout_key,
            count=count,
            permission_mode="bypassPermissions",
            model="sonnet",
            backend="cloud",
            initial_prompt=AUTO_COMMIT_PROMPT,
            use_worktree=False,
            session_mode="new",
            parent=self,
        )
        self._auto_commit_worker.status.connect(self.log.log_info)
        self._auto_commit_worker.finished_ok.connect(
            lambda: self.log.log_ok("Auto commit instances launched")
        )
        self._auto_commit_worker.finished_err.connect(self.log.log_err)
        self._auto_commit_worker.start()
