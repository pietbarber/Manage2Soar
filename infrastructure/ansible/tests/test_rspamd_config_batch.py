"""Static Rspamd configuration still repairs drift and preserves live maps."""

import importlib.util
import os
import stat
from pathlib import Path

import pytest
import yaml

basic = pytest.importorskip("ansible.module_utils.basic")
ROOT = Path(__file__).resolve().parents[1]
ROLE = ROOT / "roles/rspamd"
spec = importlib.util.spec_from_file_location(
    "rspamd_config", ROLE / "library/m2s_rspamd_config.py"
)
CONFIG = importlib.util.module_from_spec(spec)
spec.loader.exec_module(CONFIG)


class Failure(Exception):
    pass


class Files:
    def __init__(self, directory):
        self.params = {"files": [{"name": "actions.conf", "content": "reject = 15;\n"}]}
        self.check_mode = False
        self._diff = True
        self.tmpdir = str(directory)
        self.attributes = []
        self.real = basic.AnsibleModule(argument_spec={}, supports_check_mode=True)

    def fail_json(self, **result):
        raise Failure(result)

    def atomic_move(self, src, dst):
        self.real.atomic_move(src, dst)

    def load_file_common_arguments(self, attrs):
        self.attributes.append(dict(attrs))
        attrs = dict(attrs)
        if attrs.get("owner") == "_rspamd":
            assert attrs["group"] == "_rspamd"
            attrs.update(owner=str(os.getuid()), group=str(os.getgid()))
        return self.real.load_file_common_arguments(attrs)

    def set_fs_attributes_if_different(self, attrs, changed, diff=None):
        self.real.check_mode = self.check_mode
        return self.real.set_fs_attributes_if_different(attrs, changed, diff=diff)


@pytest.fixture
def files(tmp_path, monkeypatch):
    monkeypatch.setattr(basic, "_load_params", lambda: {})
    return Files(tmp_path)


def apply(files):
    return CONFIG.reconcile(files, Path(files.tmpdir))


def test_create_then_unchanged_and_do_not_touch_generated_maps(files):
    maps = Path(files.tmpdir) / "whitelists/current"
    maps.mkdir(parents=True)
    (maps / "protected_lists.map").write_text("private generated map")
    assert apply(files)["changed_files"] == ["actions.conf"]
    assert not apply(files)["changed"]
    assert (maps / "protected_lists.map").read_text() == "private generated map"
    assert "owner" not in files.attributes[-1]  # Preserve unspecified ownership.


def test_repair_deleted_content_and_permissions(files):
    apply(files)
    path = Path(files.tmpdir) / "actions.conf"
    path.unlink()
    assert apply(files)["changed"]
    path.write_text("drift")
    path.chmod(0o600)
    result = apply(files)
    assert result["changed"]
    assert path.read_text() == "reject = 15;\n"
    assert stat.S_IMODE(path.stat().st_mode) == 0o644
    assert any(diff.get("before") == "drift" for diff in result["diff"])


def test_check_mode_reports_diff_without_writing(files):
    files.check_mode = True
    result = apply(files)
    assert result["changed"]
    assert result["diff"][0]["after"] == "reject = 15;\n"
    assert not (Path(files.tmpdir) / "actions.conf").exists()


def test_replies_keeps_explicit_rspamd_ownership(files):
    files.params["files"] = [{"name": "replies.conf", "content": "reject = 15;\n"}]
    apply(files)
    assert files.attributes[-1]["owner"] == "_rspamd"
    assert files.attributes[-1]["group"] == "_rspamd"


@pytest.mark.parametrize(
    "name", ["../outside", "whitelists/current/protected_lists.map", "new.conf"]
)
def test_invalid_names_rejected_before_any_writes(files, name):
    files.params["files"].append({"name": name, "content": "not allowed"})
    with pytest.raises(Failure):
        apply(files)
    assert not (Path(files.tmpdir) / "actions.conf").exists()


def test_collection_matches_complete_static_allowlist_and_restarts_on_change():
    tasks = yaml.safe_load((ROLE / "tasks/main.yml").read_text())
    rendered = []
    for task in tasks:
        if task.get("ansible.builtin.set_fact", {}).get("m2s_rspamd_config_files"):
            expression = task["ansible.builtin.set_fact"]["m2s_rspamd_config_files"]
            if "item ~" in expression:
                rendered += [name + ".conf" for name in task["loop"]]
            else:
                rendered += [
                    name for name in CONFIG.ALLOWED if repr(name) in expression
                ]
    assert sorted(rendered) == sorted(CONFIG.ALLOWED)
    reconcile = next(t for t in tasks if "m2s_rspamd_config" in t)
    assert reconcile["notify"] == "Restart Rspamd"
    generated = [
        t for t in tasks if t.get("ansible.builtin.copy", {}).get("force") is False
    ]
    assert len(generated) == 2


def test_symlink_replacement_does_not_inherit_target_owner(files, monkeypatch):
    target = Path(files.tmpdir) / "unmanaged-target"
    target.write_text("do not modify")
    target.chmod(0o600)
    path = Path(files.tmpdir) / "actions.conf"
    path.symlink_to(target)
    original_stat = os.stat
    original_chown = os.chown
    attempted_owners = []

    def different_target_owner(name, *args, **kwargs):
        result = original_stat(name, *args, **kwargs)
        if (
            not isinstance(name, int)
            and os.fsdecode(name) == str(path)
            and path.is_symlink()
            and kwargs.get("follow_symlinks", True)
        ):
            # Model a target owned by another account without requiring root
            # to chown fixture files on the controller.
            fields = list(result)
            fields[4] = os.getuid() + 1
            return os.stat_result(fields)
        return result

    def record_chown(name, uid, gid, *args, **kwargs):
        attempted_owners.append(uid)
        return original_chown(name, uid, gid, *args, **kwargs)

    with monkeypatch.context() as context:
        context.setattr(os, "stat", different_target_owner)
        context.setattr(os, "chown", record_chown)
        assert apply(files)["changed"]
    assert os.getuid() + 1 not in attempted_owners
    assert not path.is_symlink()
    assert path.stat().st_uid == os.getuid()
    assert path.read_text() == "reject = 15;\n"
    assert target.read_text() == "do not modify"
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
