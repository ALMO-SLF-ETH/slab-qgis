"""Tests for the model catalogue: registry, releases, safe installs, and the update check."""

from __future__ import annotations

import hashlib
import io
import json
import tarfile
import zipfile
from pathlib import Path

import pytest
from qgis.core import QgsApplication
from slab_qgis import settings
from slab_qgis.catalog import core, service
from slab_qgis.catalog.core import CatalogError
from slab_qgis.tasks import run_now as _run_now  # a synchronous stand-in for the QgsTask runner

_MANIFEST = """
[model]
name = "toy_pkg"
version = "{version}"
schema = "1.2"
[invocation]
command = ["{{python}}", "{{model_dir}}/run.py"]
[runtime.TOY_PKG_BIN]
kind = "file"
default = "{{model_dir}}/bin/toy{{exe}}"
"""

_REGISTRY = {
    "schema": 1,
    "models": [
        {
            "id": "toy",
            "name": "Toy",
            "repository": "example/toy",
            "assets": {"testos-x86_64": "toy-{version}-testos.zip"},
        }
    ],
}


def _package_zip(
    version: str, *, manifest: bool = True, extra: dict[str, str] | None = None
) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        top = f"toy-{version}-testos"
        if manifest:
            zf.writestr(f"{top}/model.toml", _MANIFEST.format(version=version))
        zf.writestr(f"{top}/bin/toy", "binary")
        for name, text in (extra or {}).items():
            zf.writestr(name, text)
    return buf.getvalue()


class FakeGitHub:
    """Serves a registry, each repository's releases (latest = newest non-pre-release, as on
    GitHub), and the release files."""

    def __init__(self) -> None:
        self.files: dict[str, bytes] = {}
        self.releases: dict[str, list[dict]] = {}  # in publishing order
        self.registry: bytes | None = json.dumps(_REGISTRY).encode()

    def publish(
        self,
        repository: str,
        version: str,
        files: dict[str, bytes],
        *,
        prerelease: bool = False,
        draft: bool = False,
    ) -> None:
        assets = []
        for name, data in files.items():
            url = f"https://example.invalid/{repository}/{version}/{name}"
            self.files[url] = data
            digest = "sha256:" + hashlib.sha256(data).hexdigest()
            assets.append({"name": name, "browser_download_url": url, "digest": digest})
        self.releases.setdefault(repository, []).append(
            {
                "tag_name": f"v{version}",
                "html_url": f"https://example.invalid/{repository}/v{version}",
                "assets": assets,
                "prerelease": prerelease,
                "draft": draft,
                "published_at": "2026-12-01T10:00:00Z",
            }
        )

    def fetch(self, url: str) -> bytes:
        if url == service.REGISTRY_URL:
            if self.registry is None:
                raise CatalogError("offline")
            return self.registry
        for repository, releases in self.releases.items():
            base = f"{core.GITHUB_API}/repos/{repository}/releases"
            if url == f"{base}/latest":
                final = [r for r in releases if not r["prerelease"] and not r["draft"]]
                if not final:
                    raise CatalogError(f"404 {url}")
                return json.dumps(final[-1]).encode()
            if url == f"{base}?per_page=100":
                return json.dumps(releases[::-1]).encode()  # GitHub lists newest first
        if url in self.files:
            return self.files[url]
        raise CatalogError(f"404 {url}")

    def download(self, url: str, target: Path) -> Path:
        target.write_bytes(self.fetch(url))
        return target


@pytest.fixture
def github(qgis_app: QgsApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FakeGitHub:
    monkeypatch.setattr(service, "models_root", lambda: tmp_path / "models")
    monkeypatch.setattr(core, "platform_key", lambda *a: "testos-x86_64")
    for path in settings.registered_models():
        settings.remove_model(path)
    from qgis.core import QgsSettings

    QgsSettings().remove("slab_qgis/catalog")
    yield FakeGitHub()
    for path in settings.registered_models():
        settings.remove_model(path)
    QgsSettings().remove("slab_qgis/catalog")
    service.set_updates_enabled(False)  # as conftest set it: no real network checks in tests


# --- pure helpers ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("system", "machine", "key"),
    [
        ("win32", "AMD64", "windows-x86_64"),
        ("linux", "x86_64", "linux-x86_64"),
        ("darwin", "arm64", "macos-arm64"),
        ("linux", "aarch64", "linux-arm64"),
    ],
)
def test_platform_key(system: str, machine: str, key: str) -> None:
    assert core.platform_key(system, machine) == key


def test_version_ordering() -> None:
    assert core.is_newer("0.2.0", "0.1.9")
    assert core.is_newer("1.0", "0.9.9")
    assert core.is_newer("1.0.0", "1.0.0-rc1")  # a final release beats its pre-release
    assert not core.is_newer("0.1.0", "0.1.0")
    assert core.is_newer("0.1.0", "")  # anything beats "not installed"


def test_bundled_registry_parses() -> None:
    models = core.parse_registry(service._BUNDLED_REGISTRY.read_bytes())
    slab_pro = next(m for m in models if m.id == "slab-pro")
    assert slab_pro.repository == "ALMO-SLF-ETH/Slab-Pro"
    assert slab_pro.asset_name("windows-x86_64", "0.2.0") == "slab-pro-0.2.0-windows-x86_64.zip"


def test_unsafe_package_paths_are_rejected(tmp_path: Path) -> None:
    archive = tmp_path / "evil.zip"
    archive.write_bytes(_package_zip("1.0.0", extra={"../escape.txt": "x"}))
    with pytest.raises(CatalogError, match="unsafe path"):
        core.install_archive(archive, tmp_path / "models", "toy", "1.0.0")
    assert not (tmp_path / "escape.txt").exists()
    assert not (tmp_path / "models" / "toy" / "1.0.0").exists()


def test_tar_gz_package_installs(tmp_path: Path) -> None:
    archive = tmp_path / "toy-1.0.0.tar.gz"
    with tarfile.open(archive, "w:gz") as tf:
        data = _MANIFEST.format(version="1.0.0").encode()
        info = tarfile.TarInfo("toy-1.0.0/model.toml")
        info.size = len(data)
        tf.addfile(info, io.BytesIO(data))
    manifest = core.install_archive(archive, tmp_path / "models", "toy", "1.0.0")
    assert manifest == tmp_path / "models" / "toy" / "1.0.0" / "toy-1.0.0" / "model.toml"


def test_package_without_manifest_is_rejected_and_leaves_nothing(tmp_path: Path) -> None:
    archive = tmp_path / "toy.zip"
    archive.write_bytes(_package_zip("1.0.0", manifest=False))
    with pytest.raises(CatalogError, match=r"no model.toml"):
        core.install_archive(archive, tmp_path / "models", "toy", "1.0.0")
    assert list((tmp_path / "models" / "toy").iterdir()) == []


# --- service: install, update, check --------------------------------------------------------
def test_install_registers_the_model_and_uses_package_defaults(github: FakeGitHub) -> None:
    github.publish("example/toy", "1.0.0", {"toy-1.0.0-testos.zip": _package_zip("1.0.0")})
    settings.set_runtime_value("toy_pkg", "TOY_PKG_BIN", "/old/dev/build/toy")

    (toy,) = service.registry(github.fetch)
    result = service.install(toy, github.fetch, github.download)

    assert result.version == "1.0.0"
    assert result.manifest.is_file()
    assert settings.registered_models() == [str(result.manifest)]
    assert settings.last_model() == str(result.manifest)
    # the stale path would have overridden the packaged binary, so it is reset
    assert result.cleared_settings == ("TOY_PKG_BIN",)
    assert settings.runtime_value("toy_pkg", "TOY_PKG_BIN", "1.0.0") == ""
    # only the installed version is reset; the shared value stays for other versions
    assert settings.runtime_value("toy_pkg", "TOY_PKG_BIN") == "/old/dev/build/toy"
    assert service.installed()["toy"].version == "1.0.0"


def test_update_replaces_the_old_version(github: FakeGitHub) -> None:
    github.publish("example/toy", "1.0.0", {"toy-1.0.0-testos.zip": _package_zip("1.0.0")})
    (toy,) = service.registry(github.fetch)
    old = service.install(toy, github.fetch, github.download)

    github.publish("example/toy", "1.1.0", {"toy-1.1.0-testos.zip": _package_zip("1.1.0")})
    (update,) = service.check_updates(github.fetch)
    assert (update.kind, update.id, update.current, update.latest) == (
        "model",
        "toy",
        "1.0.0",
        "1.1.0",
    )

    new = service.install(toy, github.fetch, github.download)
    assert new.replaced == "1.0.0"
    assert settings.registered_models() == [str(new.manifest)]
    assert not old.manifest.exists()
    assert service.check_updates(github.fetch) == []


def test_checksum_mismatch_aborts_the_install(github: FakeGitHub) -> None:
    github.publish("example/toy", "1.0.0", {"toy-1.0.0-testos.zip": _package_zip("1.0.0")})
    url = next(iter(github.files))
    github.files[url] = _package_zip("1.0.0", extra={"tampered": "x"})
    (toy,) = service.registry(github.fetch)
    with pytest.raises(CatalogError, match="checksum mismatch"):
        service.install(toy, github.fetch, github.download)
    assert settings.registered_models() == []


def test_missing_platform_package_is_reported(github: FakeGitHub) -> None:
    github.publish("example/toy", "1.0.0", {"toy-1.0.0-otheros.zip": b""})
    (toy,) = service.registry(github.fetch)
    with pytest.raises(CatalogError, match=r"has no file toy-1.0.0-testos.zip"):
        service.install(toy, github.fetch, github.download)


def test_registry_falls_back_to_cache_then_bundled(github: FakeGitHub) -> None:
    assert [m.id for m in service.registry(github.fetch)] == ["toy"]  # fetched and cached
    github.registry = None  # offline
    assert [m.id for m in service.registry(github.fetch)] == ["toy"]  # from the cache
    from qgis.core import QgsSettings

    QgsSettings().remove("slab_qgis/catalog/registry")
    assert "slab-pro" in [m.id for m in service.registry(github.fetch)]  # bundled


def test_check_is_due_once_a_day(github: FakeGitHub) -> None:
    assert service.check_due(now=1_000_000.0)
    service.check_updates(github.fetch, now=1_000_000.0)
    assert not service.check_due(now=1_000_000.0 + 3600)
    assert service.check_due(now=1_000_000.0 + service.CHECK_INTERVAL_S)
    service.set_updates_enabled(False)
    assert not service.check_due(now=2_000_000.0)


def _toy(github: FakeGitHub, *versions: str, prerelease: bool = False):
    for v in versions:
        github.publish(
            "example/toy", v, {f"toy-{v}-testos.zip": _package_zip(v)}, prerelease=prerelease
        )
    (toy,) = service.registry(github.fetch)
    return toy


def test_update_can_keep_the_previous_version(github: FakeGitHub) -> None:
    toy = _toy(github, "1.0.0")
    old = service.install(toy, github.fetch, github.download)
    _toy(github, "1.1.0")
    new = service.install(toy, github.fetch, github.download, keep_previous=True)
    assert new.replaced == ""
    assert old.manifest.is_file() and new.manifest.is_file()
    assert settings.registered_models() == [str(old.manifest), str(new.manifest)]
    assert [i.version for i in service.installed_versions("toy")] == ["1.1.0", "1.0.0"]


def test_list_releases_newest_first_without_drafts(github: FakeGitHub) -> None:
    toy = _toy(github, "1.0.0", "1.2.0")
    _toy(github, "1.3.0-rc1", prerelease=True)
    github.publish("example/toy", "1.1.0", {"toy-1.1.0-otheros.zip": b""})  # other platform
    github.publish("example/toy", "9.0.0", {"toy-9.0.0-testos.zip": b""}, draft=True)
    releases = core.list_releases("example/toy", github.fetch)
    assert [r.version for r in releases] == ["1.3.0-rc1", "1.2.0", "1.1.0", "1.0.0"]
    assert [r.prerelease for r in releases] == [True, False, False, False]
    assert releases[0].published == "2026-12-01"
    usable = core.releases_for_platform(toy, releases, "testos-x86_64")
    assert [r.version for r in usable] == ["1.3.0-rc1", "1.2.0", "1.0.0"]


def test_installing_a_chosen_version_keeps_the_others(github: FakeGitHub) -> None:
    toy = _toy(github, "1.0.0", "1.1.0")
    latest = service.install(toy, github.fetch, github.download)
    assert latest.version == "1.1.0"
    releases = core.list_releases("example/toy", github.fetch)
    older = next(r for r in releases if r.version == "1.0.0")
    chosen = service.install(toy, github.fetch, github.download, release=older)
    assert chosen.replaced == ""
    assert latest.manifest.is_file() and chosen.manifest.is_file()
    # the newest installed version is the latest release, so no update is reported
    assert service.check_updates(github.fetch) == []
    # an update replaces only the newest installed version, never an older one kept on purpose
    _toy(github, "1.2.0")
    updated = service.install(toy, github.fetch, github.download)
    assert updated.replaced == "1.1.0"
    assert [i.version for i in service.installed_versions("toy")] == ["1.2.0", "1.0.0"]


def test_latest_never_replaces_a_newer_installed_version(github: FakeGitHub) -> None:
    toy = _toy(github, "1.0.0")
    _toy(github, "1.1.0-rc1", prerelease=True)
    rc = core.list_releases("example/toy", github.fetch)[0]
    service.install(toy, github.fetch, github.download, release=rc)
    result = service.install(toy, github.fetch, github.download)  # latest final: 1.0.0
    assert result.replaced == ""
    assert [i.version for i in service.installed_versions("toy")] == ["1.1.0-rc1", "1.0.0"]


def test_remove_one_version(github: FakeGitHub) -> None:
    toy = _toy(github, "1.0.0")
    old = service.install(toy, github.fetch, github.download)
    _toy(github, "1.1.0")
    new = service.install(toy, github.fetch, github.download, keep_previous=True)
    service.remove("toy", "1.1.0")
    assert not new.manifest.exists() and old.manifest.is_file()
    assert settings.registered_models() == [str(old.manifest)]
    service.uninstall("toy")
    assert service.installed_versions("toy") == []
    assert settings.registered_models() == []


def _rows(dialog) -> list[list[str]]:
    """The published models as text: model rows, each followed by its version rows."""
    from slab_qgis.panels.models_dialog import LOCAL_GROUP

    out = []
    for i in range(dialog.tree.topLevelItemCount()):
        top = dialog.tree.topLevelItem(i)
        if top.text(0) == LOCAL_GROUP:
            continue
        out.append([top.text(c) for c in range(4)])
        for j in range(top.childCount()):
            out.append([top.child(j).text(c) for c in range(4)])
    return out


def _local_rows(dialog) -> list[list[str]]:
    """The "Local models" group's rows as text."""
    from slab_qgis.panels.models_dialog import LOCAL_GROUP

    for i in range(dialog.tree.topLevelItemCount()):
        top = dialog.tree.topLevelItem(i)
        if top.text(0) == LOCAL_GROUP:
            return [[top.child(j).text(c) for c in range(4)] for j in range(top.childCount())]
    raise AssertionError("no Local models group")


def test_models_dialog_lists_installs_and_removes(github: FakeGitHub) -> None:
    from slab_qgis.panels.models_dialog import ModelsDialog

    _toy(github, "1.0.0")
    dialog = ModelsDialog(fetch=github.fetch, download=github.download, runner=_run_now)
    dialog.confirm = lambda _question: True
    selected: list[str] = []
    dialog.installed_callback = selected.append

    assert _rows(dialog) == [["Toy", "—", "1.0.0", "available"]]
    assert dialog.install_button.text() == "Install"
    assert not dialog.remove_button.isEnabled()

    dialog.install_button.click()
    rows = _rows(dialog)
    assert rows[0][1] == "1.0.0" and rows[0][3].startswith("installed 1.0.0")
    assert rows[1] == ["", "1.0.0", "", "installed"]
    assert selected and selected[-1].endswith("model.toml")
    assert dialog.remove_button.isEnabled()

    _toy(github, "1.1.0")
    dialog.refresh()
    assert _rows(dialog)[0][3] == "update available"
    assert dialog.install_button.text() == "Update"

    dialog.keep_previous.setChecked(True)
    dialog.install_button.click()
    assert [r[1] for r in _rows(dialog)] == ["1.1.0", "1.1.0", "1.0.0"]
    assert dialog.install_button.text() == "Reinstall latest"

    # select the 1.0.0 version row and remove only that version
    dialog.tree.setCurrentItem(dialog.tree.topLevelItem(0).child(1))
    assert dialog.remove_button.text() == "Remove 1.0.0"
    assert dialog.folder_button.isEnabled()
    dialog.remove_button.click()
    assert [r[1] for r in _rows(dialog)] == ["1.1.0", "1.1.0"]
    assert selected[-1] == ""

    dialog.tree.setCurrentItem(dialog.tree.topLevelItem(0))
    dialog.remove_button.click()
    assert _rows(dialog) == [["Toy", "—", "1.1.0", "removed"]]
    assert settings.registered_models() == []


def test_models_dialog_asks_before_removing(github: FakeGitHub) -> None:
    from slab_qgis.panels.models_dialog import ModelsDialog

    _toy(github, "1.0.0")
    dialog = ModelsDialog(fetch=github.fetch, download=github.download, runner=_run_now)
    questions: list[str] = []
    dialog.confirm = lambda question: questions.append(question) or False
    dialog.install_button.click()
    dialog.remove_button.click()
    assert questions == ["Delete Toy from this computer?"]
    assert [i.version for i in service.installed_versions("toy")] == ["1.0.0"]


def test_models_dialog_installs_a_chosen_version(github: FakeGitHub) -> None:
    from slab_qgis.panels.models_dialog import ModelsDialog, VersionDialog

    toy = _toy(github, "1.0.0", "1.1.0")
    _toy(github, "1.2.0-rc1", prerelease=True)
    dialog = ModelsDialog(fetch=github.fetch, download=github.download, runner=_run_now)
    offered: list[tuple[list[str], set[str]]] = []

    def pick(model, releases, installed):
        offered.append(([r.version for r in releases], installed))
        return next(r for r in releases if r.version == "1.0.0")

    dialog.pick_version = pick
    dialog.install_button.click()  # latest: 1.1.0
    dialog.versions_button.click()
    assert offered == [(["1.2.0-rc1", "1.1.0", "1.0.0"], {"1.1.0"})]
    assert [r[1] for r in _rows(dialog)] == ["1.1.0", "1.1.0", "1.0.0"]

    # the picker hides pre-releases unless asked, and marks installed versions
    releases = core.list_releases("example/toy", github.fetch)
    picker = VersionDialog(toy, releases, {"1.1.0"})
    assert picker.table.rowCount() == 2
    assert picker.table.item(0, 0).text() == "1.1.0"
    assert picker.table.item(0, 2).text() == "installed"
    assert picker.selected_release().version == "1.1.0"
    picker.prereleases.setChecked(True)
    assert picker.table.rowCount() == 3
    assert picker.table.item(0, 2).text() == "pre-release"


def test_install_retries_a_move_windows_briefly_refuses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # antivirus scanning a just-unpacked .exe makes the folder move fail for a moment
    archive = tmp_path / "toy.zip"
    archive.write_bytes(_package_zip("1.0.0"))
    real_rename = Path.rename
    failures = iter([True, True])

    def flaky_rename(self: Path, target: Path) -> Path:
        if next(failures, False):
            raise PermissionError(5, "Access is denied")
        return real_rename(self, target)

    monkeypatch.setattr(Path, "rename", flaky_rename)
    manifest = core.install_archive(archive, tmp_path / "models", "toy", "1.0.0")
    assert manifest.is_file()


def test_remove_reports_a_file_that_stays_in_use(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = tmp_path / "models" / "toy" / "1.0.0"
    folder.mkdir(parents=True)
    monkeypatch.setattr(core, "RETRY_SECONDS", 0.3)

    def locked(path, *args, **kwargs):
        raise PermissionError(32, "in use")

    monkeypatch.setattr(core.shutil, "rmtree", locked)
    with pytest.raises(CatalogError, match="in use"):
        core.remove_version(tmp_path / "models", "toy", "1.0.0")


def test_models_dialog_shows_a_release_without_this_platforms_package(github: FakeGitHub) -> None:
    from slab_qgis.panels.models_dialog import ModelsDialog

    github.publish("example/toy", "0.1.0", {})  # a release with no packages at all
    dialog = ModelsDialog(fetch=github.fetch, download=github.download, runner=_run_now)
    (row,) = _rows(dialog)
    assert row[2] == "—"  # checked, nothing installable (not "…", which means still checking)
    assert row[3] == "not available: Toy 0.1.0 has no file toy-0.1.0-testos.zip"
    assert not dialog.install_button.isEnabled()


# --- local models ---------------------------------------------------------------------------
def _local_manifest(folder: Path, version: str = "0.1.0", name: str = "local_toy") -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / "model.toml"
    text = _MANIFEST.format(version=version).replace('name = "toy_pkg"', f'name = "{name}"')
    path.write_text(text, encoding="utf-8")
    return path


def test_models_dialog_adds_reloads_and_removes_a_local_model(
    github: FakeGitHub, tmp_path: Path
) -> None:
    from slab_qgis.panels.models_dialog import ModelsDialog

    manifest = _local_manifest(tmp_path / "checkout")
    dialog = ModelsDialog(fetch=github.fetch, download=github.download, runner=_run_now)
    notified: list[str] = []
    dialog.installed_callback = notified.append
    assert _local_rows(dialog) == []

    dialog.choose_manifest = lambda: str(manifest)
    dialog.add_local_button.click()
    assert _local_rows(dialog) == [["local_toy", "0.1.0", "", "added"]]
    assert settings.registered_models() == [str(manifest)]
    assert notified == [str(manifest)]
    # the new row is selected, with the actions for a local model
    assert dialog.reload_button.isEnabled()
    assert dialog.remove_button.text() == "Remove from list"
    assert dialog.settings_button.isEnabled()  # the manifest declares a runtime setting
    assert dialog.folder_button.isEnabled()
    assert not dialog.install_button.isEnabled()

    dialog.add_local_button.click()  # the same manifest again is not added twice
    assert settings.registered_models() == [str(manifest)]
    assert "Already in the model list" in dialog.message.text()

    # a rebuilt local model: reload reads the manifest again
    _local_manifest(tmp_path / "checkout", version="0.2.0")
    dialog.reload_button.click()
    assert _local_rows(dialog) == [["local_toy", "0.2.0", "", "reloaded"]]
    assert notified[-1] == str(manifest)

    edited: list[str] = []
    dialog.edit_settings = lambda m: edited.append(f"{m.name} {m.version}")
    dialog.settings_button.click()
    assert edited == ["local_toy 0.2.0"]

    questions: list[str] = []
    dialog.confirm = lambda q: questions.append(q) or False
    dialog.remove_button.click()  # declined: nothing changes
    assert settings.registered_models() == [str(manifest)]
    assert questions[0].startswith("Remove local_toy 0.2.0 from the model list?")
    assert "Its files stay on disk" in questions[0]

    dialog.confirm = lambda _q: True
    dialog.remove_button.click()
    assert settings.registered_models() == []
    assert manifest.is_file()  # a local model's files are never deleted
    assert _local_rows(dialog) == []
    assert notified[-1] == ""


def test_models_dialog_rejects_an_invalid_local_manifest(
    github: FakeGitHub, tmp_path: Path
) -> None:
    from slab_qgis.panels.models_dialog import ModelsDialog

    bad = tmp_path / "bad.toml"
    bad.write_text("[model]\nname = 'x'\n", encoding="utf-8")
    dialog = ModelsDialog(fetch=github.fetch, download=github.download, runner=_run_now)
    dialog.choose_manifest = lambda: str(bad)
    dialog.add_local_button.click()
    assert settings.registered_models() == []
    assert dialog.message.text().startswith("Not added — invalid manifest")


def test_models_dialog_reports_a_missing_local_model(github: FakeGitHub, tmp_path: Path) -> None:
    from slab_qgis.panels.models_dialog import ModelsDialog

    manifest = _local_manifest(tmp_path / "gone")
    settings.add_model(str(manifest))
    manifest.unlink()
    dialog = ModelsDialog(fetch=github.fetch, download=github.download, runner=_run_now)
    (row,) = _local_rows(dialog)
    assert row[3] == "missing: the file was moved or deleted"


def test_installed_versions_are_not_listed_as_local(github: FakeGitHub) -> None:
    from slab_qgis.panels.models_dialog import ModelsDialog

    _toy(github, "1.0.0")
    dialog = ModelsDialog(fetch=github.fetch, download=github.download, runner=_run_now)
    dialog.install_button.click()
    assert _local_rows(dialog) == []
    # an installed version has settings too
    dialog.tree.setCurrentItem(dialog.tree.topLevelItem(0).child(0))
    assert dialog.settings_button.isEnabled()
    edited: list[str] = []
    dialog.edit_settings = lambda m: edited.append(m.version)
    dialog.settings_button.click()
    assert edited == ["1.0.0"]


def test_panel_has_only_the_model_list_and_manage_models(
    github: FakeGitHub, tmp_path: Path
) -> None:
    from qgis.PyQt.QtWidgets import QAbstractButton
    from slab_qgis.panels.main_panel import MainPanel

    panel = MainPanel()
    header_buttons = [
        b.text()
        for b in panel.findChildren(QAbstractButton)
        if b.text() in ("Manage models…", "Get models…", "Add…", "Remove", "Model settings…")
    ]
    assert header_buttons == ["Manage models…"]

    first = _local_manifest(tmp_path / "a", name="model_a")
    second = _local_manifest(tmp_path / "b", name="model_b")
    settings.add_model(str(first))  # as "Add local model…" does
    panel._on_models_changed(str(first))
    assert panel.state.manifest.name == "model_a"
    panel.state.param_values["x"] = 1  # the user's edits

    settings.add_model(str(second))
    settings.remove_model(str(second))
    panel._on_models_changed("")  # another model was removed: the current one is kept as is
    assert panel.state.manifest_path == str(first)
    assert panel.state.param_values.get("x") == 1

    settings.remove_model(str(first))
    panel._on_models_changed("")  # the current model was removed
    assert panel.state.manifest is None
