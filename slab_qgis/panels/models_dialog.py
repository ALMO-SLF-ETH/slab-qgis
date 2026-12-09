"""Dialog to install, update and remove the models the plugin offers (``models.json``).

Each offered model is a top-level row with its newest installed and latest version; its
installed versions are child rows, so several versions of one model can be kept side by side.
"Install version…" lists every published version for this platform. Network work (reading
releases, downloading a package) runs in a background :class:`QgsTask`, so QGIS stays
responsive; the dialog only updates its rows when the task reports back.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from qgis.core import QgsApplication, QgsTask
from qgis.PyQt.QtCore import Qt, QUrl
from qgis.PyQt.QtGui import QDesktopServices
from qgis.PyQt.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMessageBox,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from slab_qgis.catalog import core, net, service
from slab_qgis.catalog.core import CatalogModel, Fetch, Release

#: Runs ``work`` off the GUI thread and calls ``done(result, error)`` on the GUI thread.
Runner = Callable[[str, Callable[[], Any], Callable[[Any, Exception | None], None]], None]
#: Asks the user to choose one of ``releases`` (newest first); ``installed`` are versions present.
VersionPicker = Callable[[CatalogModel, list[Release], set[str]], Release | None]

COLUMNS = ("Model", "Version", "Latest", "Status")
_ROLE = Qt.ItemDataRole.UserRole


class _CallableTask(QgsTask):
    def __init__(self, title: str, work: Callable[[], Any], done: Callable[..., None]) -> None:
        super().__init__(title, QgsTask.Flag.CanCancel)
        self._work, self._done = work, done
        self._result: Any = None
        self._error: Exception | None = None

    def run(self) -> bool:
        try:
            self._result = self._work()
        except Exception as exc:  # reported in finished(), on the GUI thread
            self._error = exc
            return False
        return True

    def finished(self, _ok: bool) -> None:
        self._done(self._result, self._error)


_running: set[QgsTask] = set()  # keep Python references until QGIS has finished each task


def task_runner(title: str, work: Callable[[], Any], done: Callable[..., None]) -> None:
    def finish(result: Any, error: Exception | None) -> None:
        _running.discard(task)
        done(result, error)

    task = _CallableTask(title, work, finish)
    _running.add(task)
    QgsApplication.taskManager().addTask(task)


class VersionDialog(QDialog):
    """Lists a model's published versions for this platform; OK returns the selected one."""

    def __init__(
        self,
        model: CatalogModel,
        releases: list[Release],
        installed: set[str],
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle(f"Install a version of {model.name}")
        self.resize(460, 340)
        self._releases, self._installed = releases, installed

        root = QVBoxLayout(self)
        intro = QLabel(
            "Choose the version to install. Installed versions stay installed, so you can keep "
            "several and pick one in the model list."
        )
        intro.setWordWrap(True)
        root.addWidget(intro)

        self.table = QTableWidget(0, 3)
        self.table.setHorizontalHeaderLabels(("Version", "Published", ""))
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.verticalHeader().setVisible(False)
        self.table.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        self.table.doubleClicked.connect(lambda _index: self.accept())
        root.addWidget(self.table, 1)

        self.prereleases = QCheckBox("Show pre-releases")
        self.prereleases.toggled.connect(self._fill)
        root.addWidget(self.prereleases)

        self.buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        self.buttons.button(QDialogButtonBox.StandardButton.Ok).setText("Install")
        self.buttons.accepted.connect(self.accept)
        self.buttons.rejected.connect(self.reject)
        root.addWidget(self.buttons)
        self.table.itemSelectionChanged.connect(self._update_ok)
        self._fill()

    def _shown(self) -> list[Release]:
        return [r for r in self._releases if self.prereleases.isChecked() or not r.prerelease]

    def _fill(self) -> None:
        shown = self._shown()
        self.table.setRowCount(len(shown))
        for row, release in enumerate(shown):
            notes = [
                note
                for note, on in (
                    ("pre-release", release.prerelease),
                    ("installed", release.version in self._installed),
                )
                if on
            ]
            for col, text in enumerate((release.version, release.published, ", ".join(notes))):
                self.table.setItem(row, col, QTableWidgetItem(text))
        if shown:
            self.table.selectRow(0)
        self._update_ok()

    def _update_ok(self) -> None:
        self.buttons.button(QDialogButtonBox.StandardButton.Ok).setEnabled(
            self.selected_release() is not None
        )

    def selected_release(self) -> Release | None:
        model = self.table.selectionModel()
        rows = model.selectedRows() if model else []
        shown = self._shown()
        return shown[rows[0].row()] if rows and rows[0].row() < len(shown) else None


def _pick_with_dialog(parent: QWidget | None) -> VersionPicker:
    def pick(model: CatalogModel, releases: list[Release], installed: set[str]) -> Release | None:
        dialog = VersionDialog(model, releases, installed, parent)
        return dialog.selected_release() if dialog.exec() else None

    return pick


def _confirm_with_box(parent: QWidget | None) -> Callable[[str], bool]:
    def confirm(question: str) -> bool:
        answer = QMessageBox.question(parent, "Slab-QGIS — models", question)
        return answer == QMessageBox.StandardButton.Yes

    return confirm


class ModelsDialog(QDialog):
    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        fetch: Fetch = net.fetch,
        download: Callable[..., Any] = net.download,
        runner: Runner = task_runner,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("Slab-QGIS — models")
        self.resize(700, 380)
        self._fetch, self._download, self._run = fetch, download, runner
        self._models: list[CatalogModel] = service.registry()  # bundled/cached; refreshed below
        self._latest: dict[str, str] = {}
        self._checked = False  # whether a release check has finished ("…" until then)
        self._status: dict[str, str] = {}
        #: Called with the new manifest path after an install ("" after a removal), so the
        #: panel can refresh its model list and select it.
        self.installed_callback: Callable[[str], None] | None = None
        #: Asks which version to install; replaceable in tests.
        self.pick_version: VersionPicker = _pick_with_dialog(self)
        #: Asks a yes/no question before deleting files; replaceable in tests.
        self.confirm: Callable[[str], bool] = _confirm_with_box(self)

        root = QVBoxLayout(self)
        intro = QLabel(
            "Models published by ALMO-SLF-ETH. Installing downloads this platform's package and "
            "adds it to the model list, ready to run. Several versions of a model can be "
            "installed side by side; each appears in the model list with its version."
        )
        intro.setWordWrap(True)
        root.addWidget(intro)

        self.tree = QTreeWidget()
        self.tree.setColumnCount(len(COLUMNS))
        self.tree.setHeaderLabels(COLUMNS)
        self.tree.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.tree.setRootIsDecorated(True)
        self.tree.header().setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
        self.tree.itemSelectionChanged.connect(self._update_buttons)
        root.addWidget(self.tree, 1)

        buttons = QHBoxLayout()
        self.install_button = QPushButton("Install")
        self.install_button.setToolTip("Install the latest release")
        self.install_button.clicked.connect(self._on_install)
        self.versions_button = QPushButton("Install version…")
        self.versions_button.setToolTip("Choose any published version to install alongside")
        self.versions_button.clicked.connect(self._on_install_version)
        self.remove_button = QPushButton("Remove")
        self.remove_button.clicked.connect(self._on_remove)
        self.folder_button = QPushButton("Open folder")
        self.folder_button.clicked.connect(self._on_open_folder)
        self.refresh_button = QPushButton("Check for updates")
        self.refresh_button.clicked.connect(self.refresh)
        for b in (
            self.install_button,
            self.versions_button,
            self.remove_button,
            self.folder_button,
            self.refresh_button,
        ):
            buttons.addWidget(b)
        buttons.addStretch(1)
        root.addLayout(buttons)

        self.keep_previous = QCheckBox("Keep the previous version when updating")
        root.addWidget(self.keep_previous)
        self.daily_check = QCheckBox("Check for model updates once a day")
        self.daily_check.setChecked(service.updates_enabled())
        self.daily_check.toggled.connect(service.set_updates_enabled)
        root.addWidget(self.daily_check)

        close = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        close.rejected.connect(self.reject)
        root.addWidget(close)

        self._fill()
        self.refresh()

    # -- tree --------------------------------------------------------------------------------
    def _fill(self) -> None:
        selected = self._selection()
        self.tree.clear()
        restore: QTreeWidgetItem | None = None
        for model in self._models:
            versions = service.installed_versions(model.id)
            current = versions[0].version if versions else ""
            latest = self._latest.get(model.id, "")
            status = self._status.get(model.id) or self._default_status(current, latest)
            shown_latest = latest or ("—" if self._checked else "…")
            top = QTreeWidgetItem([model.name, current or "—", shown_latest, status])
            top.setData(0, _ROLE, (model.id, ""))
            if model.description:
                top.setToolTip(0, model.description)
            for item in versions:
                child = QTreeWidgetItem(["", item.version, "", "installed"])
                child.setData(0, _ROLE, (model.id, item.version))
                folder = str(service.models_root() / model.id / item.version)
                for col in range(len(COLUMNS)):
                    child.setToolTip(col, folder)
                top.addChild(child)
                if selected == (model.id, item.version):
                    restore = child
            self.tree.addTopLevelItem(top)
            top.setExpanded(True)
            # the model row if it was selected, or if its selected version is gone
            if restore is None and selected is not None and selected[0] == model.id:
                restore = top
        if restore is None and self.tree.topLevelItemCount():
            restore = self.tree.topLevelItem(0)
        if restore is not None:
            self.tree.setCurrentItem(restore)
        for col in range(len(COLUMNS) - 1):
            self.tree.resizeColumnToContents(col)
        self._update_buttons()

    @staticmethod
    def _default_status(current: str, latest: str) -> str:
        if not latest:
            return "not installed" if not current else "installed"
        if not current:
            return "available"
        return "update available" if core.is_newer(latest, current) else "up to date"

    def _selection(self) -> tuple[str, str] | None:
        """(model id, version) of the selected row; version is "" for a model row."""
        items = self.tree.selectedItems()
        if not items:
            return None
        data = items[0].data(0, _ROLE)
        return (str(data[0]), str(data[1])) if data else None

    def _selected(self) -> CatalogModel | None:
        sel = self._selection()
        return next((m for m in self._models if sel and m.id == sel[0]), None)

    def _update_buttons(self) -> None:
        model = self._selected()
        sel = self._selection()
        versions = service.installed_versions(model.id) if model else []
        current = versions[0].version if versions else ""
        latest = self._latest.get(model.id, "") if model else ""
        self.install_button.setText(
            "Update"
            if current and latest and core.is_newer(latest, current)
            else "Reinstall latest"
            if current and latest == current
            else "Install latest"
            if current
            else "Install"
        )
        self.install_button.setEnabled(model is not None and bool(latest))
        self.versions_button.setEnabled(model is not None)
        version = sel[1] if sel else ""
        if version:
            self.remove_button.setText(f"Remove {version}")
            self.remove_button.setEnabled(True)
        else:
            self.remove_button.setText("Remove all versions" if len(versions) > 1 else "Remove")
            self.remove_button.setEnabled(bool(versions))
        self.folder_button.setEnabled(bool(version))

    # -- actions -----------------------------------------------------------------------------
    def refresh(self) -> None:
        """Re-read the registry and each model's latest release in the background."""
        self.refresh_button.setEnabled(False)

        def work() -> tuple[list[CatalogModel], dict[str, str], dict[str, str]]:
            models = service.registry(self._fetch)
            latest: dict[str, str] = {}
            errors: dict[str, str] = {}
            for m in models:
                try:
                    release = core.latest_release(m.repository, self._fetch)
                    core.pick_asset(m, release, core.platform_key())  # offered for this machine?
                    latest[m.id] = release.version
                except core.CatalogError as exc:
                    errors[m.id] = str(exc)
            return models, latest, errors

        def done(result: Any, error: Exception | None) -> None:
            self.refresh_button.setEnabled(True)
            self._checked = True
            if error is not None:
                self._status = {m.id: f"could not check: {error}" for m in self._models}
            else:
                self._models, self._latest, errors = result
                self._status = {mid: f"not available: {msg}" for mid, msg in errors.items()}
            self._fill()

        self._run("Checking for Slab-QGIS models", work, done)

    def _install(self, model: CatalogModel, release: Release | None = None) -> None:
        self._status[model.id] = "downloading…"
        self._fill()
        self.install_button.setEnabled(False)
        self.versions_button.setEnabled(False)
        keep = self.keep_previous.isChecked()

        def done(result: Any, error: Exception | None) -> None:
            if error is not None:
                self._status[model.id] = f"install failed: {error}"
            else:
                note = f"installed {result.version}"
                if result.replaced:
                    note += f" (replaced {result.replaced})"
                if result.cleared_settings:
                    note += "; reset " + ", ".join(result.cleared_settings) + " to the package's"
                self._status[model.id] = note
                if self.installed_callback is not None:
                    self.installed_callback(str(result.manifest))
            self._fill()

        self._run(
            f"Installing {model.name}",
            lambda: service.install(
                model, self._fetch, self._download, release=release, keep_previous=keep
            ),
            done,
        )

    def _on_install(self) -> None:
        model = self._selected()
        if model is not None:
            self._install(model)

    def _on_install_version(self) -> None:
        model = self._selected()
        if model is None:
            return
        self._status[model.id] = "reading the published versions…"
        self._fill()

        def work() -> list[Release]:
            releases = core.list_releases(model.repository, self._fetch)
            return core.releases_for_platform(model, releases, core.platform_key())

        def done(result: Any, error: Exception | None) -> None:
            self._status.pop(model.id, None)
            if error is not None:
                self._status[model.id] = f"could not list versions: {error}"
            elif not result:
                self._status[model.id] = "no published version for this platform"
            self._fill()
            if error is not None or not result:
                return
            have = {item.version for item in service.installed_versions(model.id)}
            release = self.pick_version(model, result, have)
            if release is not None:
                self._install(model, release)

        self._run(f"Listing {model.name} versions", work, done)

    def _on_remove(self) -> None:
        model, sel = self._selected(), self._selection()
        if model is None or sel is None:
            return
        version = sel[1]
        if version:
            question = f"Delete {model.name} {version} from this computer?"
        else:
            count = len(service.installed_versions(model.id))
            question = (
                f"Delete all {count} installed versions of {model.name} from this computer?"
                if count > 1
                else f"Delete {model.name} from this computer?"
            )
        if not self.confirm(question):
            return
        try:
            if version:
                service.remove(model.id, version)
                self._status[model.id] = f"removed {version}"
            else:
                service.uninstall(model.id)
                self._status[model.id] = "removed"
        except core.CatalogError as exc:  # a file still in use, e.g. by a running simulation
            self._status[model.id] = f"could not remove: {exc}"
        if self.installed_callback is not None:
            self.installed_callback("")
        self._fill()

    def _on_open_folder(self) -> None:
        sel = self._selection()
        if sel and sel[1]:
            folder = service.models_root() / sel[0] / sel[1]
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder)))
