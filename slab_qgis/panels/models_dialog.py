"""The "Manage models" dialog: every way to add, update, configure and remove a model.

Published models (those the plugin offers, ``models.json``) are top-level rows with their newest
installed and latest version; their installed versions are child rows, so several versions of one
model can be kept side by side. "Install version…" lists every published version for this
platform. Network work (reading releases, downloading a package) runs in a background
:class:`QgsTask`, so QGIS stays responsive; the dialog only updates its rows when the task reports
back.

Local models -- registered from a ``model.toml`` on disk, e.g. a source checkout or a package
built locally -- are listed under "Local models". They can be added, reloaded after their files
changed (how a local model is updated) and removed from the list; their files are never deleted.

Any installed or local version's runtime settings (e.g. the binary's path) are edited from here
with "Model settings…". Removing anything asks for confirmation first.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

from qgis.PyQt.QtCore import Qt, QUrl
from qgis.PyQt.QtGui import QDesktopServices
from qgis.PyQt.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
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

from slab_qgis import engine, settings
from slab_qgis.catalog import core, net, service
from slab_qgis.catalog.core import CatalogModel, Fetch, Release
from slab_qgis.tasks import Runner, task_runner

#: Asks the user to choose one of ``releases`` (newest first); ``installed`` are versions present.
VersionPicker = Callable[[CatalogModel, list[Release], set[str]], Release | None]

COLUMNS = ("Model", "Version", "Latest", "Status")
_ROLE = Qt.ItemDataRole.UserRole
#: Row kinds stored under _ROLE as (kind, model id, key): a published model ("model", id, ""), one
#: of its installed versions ("version", id, version), the local group ("group", "", "") and a
#: local model ("local", "", manifest path).
_MODEL, _VERSION, _GROUP, _LOCAL = "model", "version", "group", "local"
LOCAL_GROUP = "Local models"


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
        answer = QMessageBox.question(
            parent,
            "Slab-QGIS — manage models",
            question,
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,  # removing is never the default
        )
        return answer == QMessageBox.StandardButton.Yes

    return confirm


def _choose_manifest_with_dialog(parent: QWidget | None) -> Callable[[], str]:
    def choose() -> str:
        path, _ = QFileDialog.getOpenFileName(
            parent,
            "Select a model manifest (model.toml)",
            "",
            "Model manifest (*.toml);;All files (*)",
        )
        return path

    return choose


def _edit_settings_with_dialog(parent: QWidget | None) -> Callable[[Any], None]:
    def edit(manifest: Any) -> None:
        from slab_qgis.panels.settings_dialog import RuntimeSettingsDialog

        RuntimeSettingsDialog(manifest, parent).exec()

    return edit


def local_models() -> list[str]:
    """Registered manifests that are not installed packages: the user's local models."""
    root = service.models_root().resolve()
    local = []
    for path in settings.registered_models():
        try:
            inside = Path(path).resolve().is_relative_to(root)
        except OSError:
            inside = False
        if not inside:
            local.append(path)
    return local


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
        self.setWindowTitle("Slab-QGIS — manage models")
        self.resize(760, 460)
        self._fetch, self._download, self._run = fetch, download, runner
        self._models: list[CatalogModel] = service.registry()  # bundled/cached; refreshed below
        self._latest: dict[str, str] = {}
        self._checked = False  # whether a release check has finished ("…" until then)
        self._status: dict[str, str] = {}  # published model id -> status note
        self._local_status: dict[str, str] = {}  # local manifest path -> status note
        #: Called with a manifest path after an install, an added or reloaded local model, so the
        #: panel can refresh its model list and select it; called with "" after a removal.
        self.installed_callback: Callable[[str], None] | None = None
        #: Asks which version to install; replaceable in tests.
        self.pick_version: VersionPicker = _pick_with_dialog(self)
        #: Asks a yes/no question before removing anything; replaceable in tests.
        self.confirm: Callable[[str], bool] = _confirm_with_box(self)
        #: Asks for a local model's manifest ("" when cancelled); replaceable in tests.
        self.choose_manifest: Callable[[], str] = _choose_manifest_with_dialog(self)
        #: Opens a model version's runtime settings; replaceable in tests.
        self.edit_settings: Callable[[Any], None] = _edit_settings_with_dialog(self)

        root = QVBoxLayout(self)
        intro = QLabel(
            "Install, update and remove the models published by ALMO-SLF-ETH, or add local models "
            "from their manifest (model.toml). Several versions of a model can be installed side "
            "by side; each appears in the model list with its version."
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

        self.install_button = QPushButton("Install")
        self.install_button.setToolTip("Install the latest release")
        self.install_button.clicked.connect(self._on_install)
        self.versions_button = QPushButton("Install version…")
        self.versions_button.setToolTip("Choose any published version to install alongside")
        self.versions_button.clicked.connect(self._on_install_version)
        self.refresh_button = QPushButton("Check for updates")
        self.refresh_button.setToolTip("Look up the latest release of every published model")
        self.refresh_button.clicked.connect(self.refresh)
        self.add_local_button = QPushButton("Add local model…")
        self.add_local_button.setToolTip("Add a model from its manifest (model.toml) on disk")
        self.add_local_button.clicked.connect(self._on_add_local)
        self.reload_button = QPushButton("Reload")
        self.reload_button.setToolTip(
            "Read the local model's manifest again, e.g. after it was rebuilt or updated on disk"
        )
        self.reload_button.clicked.connect(self._on_reload_local)
        self.settings_button = QPushButton("Model settings…")
        self.settings_button.setToolTip("Configure this version's runtime settings")
        self.settings_button.clicked.connect(self._on_settings)
        self.folder_button = QPushButton("Open folder")
        self.folder_button.clicked.connect(self._on_open_folder)
        self.remove_button = QPushButton("Remove")
        self.remove_button.clicked.connect(self._on_remove)

        for group in (
            (self.install_button, self.versions_button, self.refresh_button),
            (
                self.add_local_button,
                self.reload_button,
                self.settings_button,
                self.folder_button,
                self.remove_button,
            ),
        ):
            row = QHBoxLayout()
            for button in group:
                row.addWidget(button)
            row.addStretch(1)
            root.addLayout(row)

        self.keep_previous = QCheckBox("Keep the previous version when updating")
        root.addWidget(self.keep_previous)
        self.daily_check = QCheckBox("Check for model updates once a day")
        self.daily_check.setChecked(service.updates_enabled())
        self.daily_check.toggled.connect(service.set_updates_enabled)
        root.addWidget(self.daily_check)

        #: The outcome of the last local action (add, reload, remove) or what blocked it.
        self.message = QLabel("")
        self.message.setWordWrap(True)
        root.addWidget(self.message)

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
            top.setData(0, _ROLE, (_MODEL, model.id, ""))
            if model.description:
                top.setToolTip(0, model.description)
            for item in versions:
                child = QTreeWidgetItem(["", item.version, "", "installed"])
                child.setData(0, _ROLE, (_VERSION, model.id, item.version))
                folder = str(service.models_root() / model.id / item.version)
                for col in range(len(COLUMNS)):
                    child.setToolTip(col, folder)
                top.addChild(child)
                if selected == (_VERSION, model.id, item.version):
                    restore = child
            self.tree.addTopLevelItem(top)
            top.setExpanded(True)
            # the model row if it was selected, or if its selected version is gone
            if restore is None and selected is not None and selected[1] == model.id:
                restore = top
        restore = self._fill_local(selected) or restore
        if restore is None and self.tree.topLevelItemCount():
            restore = self.tree.topLevelItem(0)
        if restore is not None:
            self.tree.setCurrentItem(restore)
        for col in range(len(COLUMNS) - 1):
            self.tree.resizeColumnToContents(col)
        self._update_buttons()

    def _fill_local(self, selected: tuple[str, str, str] | None) -> QTreeWidgetItem | None:
        """Add the "Local models" group; return the row to select if it holds the selection."""
        paths = local_models()
        hint = "" if paths else "none — use 'Add local model…'"
        group = QTreeWidgetItem([LOCAL_GROUP, "", "", hint])
        group.setData(0, _ROLE, (_GROUP, "", ""))
        group.setToolTip(0, "Models added from a manifest on disk; their files are not managed")
        restore = group if selected is not None and selected[0] == _GROUP else None
        for path in paths:
            name, version, note = self._describe_local(path)
            child = QTreeWidgetItem([name, version, "", self._local_status.get(path) or note])
            child.setData(0, _ROLE, (_LOCAL, "", path))
            for col in range(len(COLUMNS)):
                child.setToolTip(col, path)
            group.addChild(child)
            if selected == (_LOCAL, "", path):
                restore = child
        self.tree.addTopLevelItem(group)
        group.setExpanded(True)
        return restore

    @staticmethod
    def _describe_local(path: str) -> tuple[str, str, str]:
        """(name, version, status) of a local model's row."""
        if not Path(path).is_file():
            return Path(path).name, "", "missing: the file was moved or deleted"
        if not engine.AVAILABLE:
            return Path(path).name, "", "local"
        try:
            manifest = engine.load_manifest(path)
        except Exception as exc:
            return Path(path).name, "", f"invalid manifest: {exc}"
        return str(manifest.name), str(manifest.version), "local"

    @staticmethod
    def _default_status(current: str, latest: str) -> str:
        if not latest:
            return "not installed" if not current else "installed"
        if not current:
            return "available"
        return "update available" if core.is_newer(latest, current) else "up to date"

    def _selection(self) -> tuple[str, str, str] | None:
        """(kind, model id, key) of the selected row; see the _ROLE comment for the kinds."""
        items = self.tree.selectedItems()
        if not items:
            return None
        data = items[0].data(0, _ROLE)
        return (str(data[0]), str(data[1]), str(data[2])) if data else None

    def _selected(self) -> CatalogModel | None:
        """The published model of the selected row (``None`` for local rows)."""
        sel = self._selection()
        if sel is None or sel[0] not in (_MODEL, _VERSION):
            return None
        return next((m for m in self._models if m.id == sel[1]), None)

    def _selected_manifest_path(self) -> str:
        """The manifest of the selected installed version or local model ("" for other rows)."""
        sel = self._selection()
        if sel is None:
            return ""
        if sel[0] == _LOCAL:
            return sel[2]
        if sel[0] == _VERSION:
            for item in service.installed_versions(sel[1]):
                if item.version == sel[2]:
                    return str(item.manifest)
        return ""

    def _load_selected_manifest(self) -> Any | None:
        path = self._selected_manifest_path()
        if not path or not engine.AVAILABLE:
            return None
        try:
            return engine.load_manifest(path)
        except Exception:
            return None

    def _update_buttons(self) -> None:
        sel = self._selection()
        kind = sel[0] if sel else ""
        model = self._selected()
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
        self.reload_button.setEnabled(kind == _LOCAL)

        if kind == _VERSION:
            self.remove_button.setText(f"Remove {sel[2]}" if sel else "Remove")
            self.remove_button.setEnabled(True)
        elif kind == _LOCAL:
            self.remove_button.setText("Remove from list")
            self.remove_button.setEnabled(True)
        else:
            self.remove_button.setText("Remove all versions" if len(versions) > 1 else "Remove")
            self.remove_button.setEnabled(bool(versions))
        self.folder_button.setEnabled(kind in (_VERSION, _LOCAL))
        manifest = self._load_selected_manifest() if kind in (_VERSION, _LOCAL) else None
        self.settings_button.setEnabled(bool(manifest is not None and manifest.runtime))

    def _notify(self, path: str) -> None:
        if self.installed_callback is not None:
            self.installed_callback(path)

    # -- published models --------------------------------------------------------------------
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
                self._notify(str(result.manifest))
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

    # -- local models ------------------------------------------------------------------------
    def _on_add_local(self) -> None:
        path = self.choose_manifest()
        if not path:
            return
        if path in settings.registered_models():
            self.message.setText(f"Already in the model list: {path}")
            return
        if engine.AVAILABLE:
            try:
                manifest = engine.load_manifest(path)  # validate before registering
            except Exception as exc:
                self.message.setText(f"Not added — invalid manifest: {exc}")
                return
            label = f"{manifest.name} {manifest.version}"
        else:
            label = Path(path).name
        settings.add_model(path)
        self._local_status[path] = "added"
        self.message.setText(f"Added {label}.")
        self._notify(path)
        self._fill()
        self._select_local(path)

    def _on_reload_local(self) -> None:
        sel = self._selection()
        if sel is None or sel[0] != _LOCAL:
            return
        path = sel[2]
        name, version, note = self._describe_local(path)
        if note != "local":
            self._local_status[path] = note
            self.message.setText(f"Could not reload {name}: {note}")
        else:
            self._local_status[path] = "reloaded"
            self.message.setText(f"Reloaded {name} {version}.")
            self._notify(path)
        self._fill()

    def _select_local(self, path: str) -> None:
        group = self.tree.topLevelItem(self.tree.topLevelItemCount() - 1)
        for i in range(group.childCount() if group is not None else 0):
            child = group.child(i)
            if child.data(0, _ROLE) == (_LOCAL, "", path):
                self.tree.setCurrentItem(child)
                return

    # -- any model ---------------------------------------------------------------------------
    def _on_settings(self) -> None:
        manifest = self._load_selected_manifest()
        if manifest is not None and manifest.runtime:
            self.edit_settings(manifest)

    def _on_remove(self) -> None:
        sel = self._selection()
        if sel is None:
            return
        if sel[0] == _LOCAL:
            self._remove_local(sel[2])
            return
        model = self._selected()
        if model is None:
            return
        version = sel[2] if sel[0] == _VERSION else ""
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
        self._notify("")
        self._fill()

    def _remove_local(self, path: str) -> None:
        name, version, _note = self._describe_local(path)
        label = f"{name} {version}".strip()
        question = (
            f"Remove {label} from the model list?\n\nIts files stay on disk:\n{Path(path).parent}"
        )
        if not self.confirm(question):
            return
        settings.remove_model(path)
        self._local_status.pop(path, None)
        self.message.setText(f"Removed {label} from the model list; its files were not deleted.")
        self._notify("")
        self._fill()

    def _on_open_folder(self) -> None:
        sel = self._selection()
        if sel is None:
            return
        if sel[0] == _VERSION:
            folder = service.models_root() / sel[1] / sel[2]
        elif sel[0] == _LOCAL:
            folder = Path(sel[2]).parent
        else:
            return
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder)))
