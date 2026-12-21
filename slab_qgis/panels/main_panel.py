"""The main dockable panel: a model selector plus a tab per workflow section.

The tabs read left to right in workflow order:

1. **Pre-processing** -- model-independent data prep (e.g. download a DEM for a region).
2. **Parameters**     -- the model's inputs *and* parameters, built from its manifest (the DEM and
   release-zone layers are chosen here). It is also the whole study page: a sweep is enabled here,
   the parameters to vary (each with a range + distribution) are picked beside their values, and
   the sweep method (scheme + steps/samples/seed) and live simulation count live here too.
3. **Run**            -- name, output folder, output selection, launch and monitor.
4. **Results**        -- browse and inspect the runs produced, and build weighted hazard maps.

The model is chosen at the top from a **persistent list** of registered models (stored in
:class:`QgsSettings`, so it survives restarts). "Manage models…" opens the one place where models
are installed, updated, configured and removed -- published ones and local ones alike (see
:mod:`slab_qgis.panels.models_dialog`). Each model's runtime settings (e.g. ``SLAB_PRO_BIN``) are
persisted per model version, so a re-selected model keeps its configured paths. Every page
reads the active model (and the user's selections) from a shared
:class:`~slab_qgis.state.StudyState`.
"""

from __future__ import annotations

from pathlib import Path

from qgis.gui import QgsDockWidget
from qgis.PyQt.QtCore import Qt
from qgis.PyQt.QtWidgets import (
    QComboBox,
    QHBoxLayout,
    QLabel,
    QTabWidget,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from slab_qgis import engine, settings
from slab_qgis.panels.parameters_page import ParametersPage
from slab_qgis.panels.preprocessing_page import PreprocessingPage
from slab_qgis.panels.results_page import ResultsPage
from slab_qgis.panels.run_page import RunPage
from slab_qgis.state import StudyState

#: Tab titles, left to right in workflow order: prepare data, then set up, run and inspect a study.
PAGE_TITLES = ("Pre-processing", "Parameters", "Run", "Results")


class MainPanel(QgsDockWidget):
    """A dock widget: model selector on top, one tab per workflow section below."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__("Slab-QGIS", parent)
        # A stable object name lets QGIS save and restore the dock's geometry/state.
        self.setObjectName("SlabQgisPanel")
        self.state = StudyState(self)

        container = QWidget(self)
        outer = QVBoxLayout(container)
        outer.setContentsMargins(6, 6, 6, 6)
        outer.addLayout(self._build_header())

        # One tab per workflow section (plus a trailing Pre-processing tab), added in PAGE_TITLES
        # order so the tab index matches.
        self._tabs = QTabWidget(container)
        self._tabs.addTab(PreprocessingPage(self), PAGE_TITLES[0])
        self._tabs.addTab(ParametersPage(self.state), PAGE_TITLES[1])
        self._tabs.addTab(RunPage(self.state), PAGE_TITLES[2])
        self._tabs.addTab(ResultsPage(self.state), PAGE_TITLES[3])
        # Open on Parameters — the usual starting point; Pre-processing (left) is optional prep.
        self._tabs.setCurrentIndex(PAGE_TITLES.index("Parameters"))
        outer.addWidget(self._tabs, 1)

        self.setWidget(container)

    # -- model selector ----------------------------------------------------------------
    def _build_header(self) -> QVBoxLayout:
        header = QVBoxLayout()
        row = QHBoxLayout()
        row.addWidget(QLabel("Model:"))

        # A persistent list of models to pick from; everything else is in "Manage models…".
        self._model_combo = QComboBox()
        self._model_combo.setToolTip("Choose a registered model")
        self._model_combo.currentIndexChanged.connect(self._on_model_selected)
        row.addWidget(self._model_combo, 1)

        manage_button = QToolButton()
        manage_button.setText("Manage models…")
        manage_button.setToolTip(
            "Install, update and remove models, add local ones and edit their settings"
        )
        manage_button.clicked.connect(self.open_models_dialog)
        row.addWidget(manage_button, 0)
        header.addLayout(row)

        self._model_status = QLabel(self._default_status())
        self._model_status.setWordWrap(True)
        self._model_status.setEnabled(False)
        header.addWidget(self._model_status)

        self._refresh_models(select=settings.last_model())
        return header

    def _default_status(self) -> str:
        if not engine.AVAILABLE:
            return f"Engine not installed. {engine.INSTALL_HINT}"
        return "No model selected. Use 'Manage models…' to install one or add a local one."

    def _label_for_path(self, path: str) -> str:
        """A human label for a registered model: 'name version', or the filename if it won't
        load (e.g. a moved/deleted manifest)."""
        if engine.AVAILABLE:
            try:
                m = engine.load_manifest(path)
                return f"{m.name} {m.version}"
            except Exception:
                return f"{Path(path).name} (invalid)"
        return Path(path).name

    def _refresh_models(self, select: str = "", reload: bool = False) -> None:
        """Rebuild the combo from the registry, then select ``select`` (by path) if present.

        The selected model is (re)loaded only if it changed or ``reload`` is set, so refreshing
        the list (e.g. after another model was removed) keeps the user's parameter values.
        """
        models = settings.registered_models()
        self._model_combo.blockSignals(True)
        self._model_combo.clear()
        for path in models:
            self._model_combo.addItem(self._label_for_path(path), path)
            self._model_combo.setItemData(
                self._model_combo.count() - 1, path, Qt.ItemDataRole.ToolTipRole
            )
        target = select if select in models else (models[0] if models else "")
        index = models.index(target) if target in models else -1
        self._model_combo.setCurrentIndex(index)
        self._model_combo.blockSignals(False)
        # setCurrentIndex above was signal-blocked, so drive the load explicitly.
        if reload or target != (self.state.manifest_path or "") or self.state.manifest is None:
            self._load_current_model()

    def _load_current_model(self) -> None:
        path = self._model_combo.currentData()
        if not path:
            self.state.set_manifest(None)
            self._model_status.setText(self._default_status())
            return
        if not engine.AVAILABLE:
            self._model_status.setText(f"Engine not installed. {engine.INSTALL_HINT}")
            return
        try:
            manifest = engine.load_manifest(path)
        except Exception as exc:
            self.state.set_manifest(None)
            self._model_status.setText(f"Invalid manifest: {exc}")
            return
        self.state.set_manifest(manifest, path)
        settings.set_last_model(path)
        self._model_status.setText(
            f"Loaded {manifest.name} {manifest.version} — "
            f"{len(manifest.inputs)} inputs, {len(manifest.params)} parameters."
        )

    def _on_model_selected(self, _index: int) -> None:
        self._load_current_model()

    def open_models_dialog(self) -> None:
        from slab_qgis.panels.models_dialog import ModelsDialog

        dialog = ModelsDialog(self)
        dialog.installed_callback = self._on_models_changed
        dialog.exec()

    def _on_models_changed(self, path: str) -> None:
        """After the dialog installed, added or reloaded ``path`` (select and load it), or removed
        a model ("": keep the current one if it is still registered)."""
        if path:
            self._refresh_models(select=path, reload=True)
        else:
            self._refresh_models(select=self.state.manifest_path or settings.last_model())
