"""Exercise scheduled-unit reconciliation without changing this host's systemd."""

import copy
import importlib.util
import os
import stat
from pathlib import Path

import pytest
import yaml

basic = pytest.importorskip("ansible.module_utils.basic")

ANSIBLE = Path(__file__).resolve().parents[1]
ROLE = ANSIBLE / "roles/m2s-app"
SPEC = importlib.util.spec_from_file_location(
    "m2s_scheduled_jobs", ROLE / "library/m2s_scheduled_jobs.py"
)
JOBS = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(JOBS)
JOB = dict(
    name="clearsessions",
    service="[Service]\nExecStart=/app/manage clearsessions\n",
    timer="[Timer]\nOnCalendar=daily\nPersistent=true\n",
)


class ModuleFailure(Exception):
    pass


class Host:
    def __init__(self, directory, check=False):
        self.params = {"jobs": [copy.deepcopy(JOB)]}
        self.check_mode = check
        self._diff = False
        self.tmpdir = str(directory)
        self.states = {}
        self.enablement = {}
        self.commands = []
        self.fail_action = None
        # Reuse Ansible's real atomic and metadata operations. This simulated
        # host's root account maps to the test user's uid/gid (no sudo needed).
        self.files = basic.AnsibleModule(argument_spec={}, supports_check_mode=True)
        self.files.check_mode = check

    def fail_json(self, **result):
        raise ModuleFailure(result)

    def get_bin_path(self, name, required=False):
        return name

    def load_file_common_arguments(self, args):
        assert args["owner"] == args["group"] == "root"
        args = dict(args, owner=str(os.getuid()), group=str(os.getgid()))
        return self.files.load_file_common_arguments(args)

    def atomic_move(self, src, dst):
        return self.files.atomic_move(src, dst)

    def set_fs_attributes_if_different(self, args, changed):
        return self.files.set_fs_attributes_if_different(args, changed)

    def run_command(self, args):
        self.commands.append(args)
        action = args[1]
        if action == "is-enabled":
            values = [
                self.enablement.get(
                    name, self.states.get(name, {}).get("UnitFileState", "not-found")
                )
                for name in args[2:]
            ]
            return (0 if "enabled" in values else 1), "\n".join(values), ""
        if action == "show":
            chunks = []
            for name in args[4:]:
                state = self.states.get(
                    name,
                    dict(
                        LoadState="not-found",
                        ActiveState="inactive",
                        UnitFileState="",
                        NeedDaemonReload="no",
                    ),
                )
                chunks.append(
                    "Id="
                    + name
                    + "\n"
                    + "\n".join(k + "=" + v for k, v in state.items())
                )
            return 0, "\n\n".join(chunks), ""
        if action == self.fail_action:
            return 1, "", "simulated systemctl failure"
        if action == "daemon-reload":
            for path in Path(self.tmpdir).glob("m2s-*.*"):
                self.states.setdefault(
                    path.name,
                    dict(
                        LoadState="loaded",
                        ActiveState="inactive",
                        UnitFileState="disabled",
                        NeedDaemonReload="no",
                    ),
                )
            for state in self.states.values():
                state["NeedDaemonReload"] = "no"
        for name in args[2:]:
            if action in ("start", "restart", "stop"):
                self.states[name]["ActiveState"] = (
                    "inactive" if action == "stop" else "active"
                )
            elif action in ("enable", "disable"):
                self.enablement[name] = "enabled" if action == "enable" else "disabled"
                self.states[name]["UnitFileState"] = (
                    "enabled" if action == "enable" else "disabled"
                )
        return 0, "", ""


@pytest.fixture
def host(tmp_path, monkeypatch):
    monkeypatch.setattr(basic, "_load_params", lambda: {})
    return Host(tmp_path)


def apply(host):
    return JOBS.reconcile(host, Path(host.tmpdir))


def test_fresh_install_then_unchanged_run(host):
    result = apply(host)
    assert len(result["changed_files"]) == 2
    assert result["actions"] == [
        ["daemon-reload"],
        ["enable", "m2s-clearsessions.timer"],
        ["start", "m2s-clearsessions.timer"],
    ]
    for suffix in ("service", "timer"):
        path = Path(host.tmpdir) / ("m2s-clearsessions." + suffix)
        assert path.read_text() == JOB[suffix]
        assert stat.S_IMODE(path.stat().st_mode) == 0o644
    host.commands.clear()
    assert apply(host) == dict(changed=False, changed_files=[], actions=[])
    assert len(host.commands) == 3  # Batched live-state queries, no writes/reloads.


@pytest.mark.parametrize("suffix", ["service", "timer"])
def test_deleted_file_is_repaired(host, suffix):
    apply(host)
    (Path(host.tmpdir) / ("m2s-clearsessions." + suffix)).unlink()
    result = apply(host)
    assert result["changed_files"] == ["m2s-clearsessions." + suffix]
    assert ["daemon-reload"] in result["actions"]


def test_permissions_are_repaired(host):
    apply(host)
    path = Path(host.tmpdir) / "m2s-clearsessions.timer"
    path.chmod(0o600)
    assert apply(host)["changed"]
    assert stat.S_IMODE(path.stat().st_mode) == 0o644


def test_changed_schedule_restarts_timer_but_service_change_does_not(host):
    apply(host)
    host.params["jobs"][0]["timer"] += "AccuracySec=1s\n"
    result = apply(host)
    assert result["actions"] == [
        ["daemon-reload"],
        ["restart", "m2s-clearsessions.timer"],
    ]
    host.params["jobs"][0]["service"] += "TimeoutStartSec=300\n"
    assert apply(host)["actions"] == [["daemon-reload"]]


def test_stopped_disabled_timer_is_repaired_without_file_changes(host):
    apply(host)
    host.states["m2s-clearsessions.timer"].update(
        ActiveState="inactive", UnitFileState="disabled"
    )
    host.enablement["m2s-clearsessions.timer"] = "disabled"
    assert apply(host)["actions"] == [
        ["enable", "m2s-clearsessions.timer"],
        ["start", "m2s-clearsessions.timer"],
    ]


def test_pending_reload_is_not_missed_when_disk_content_matches(host):
    apply(host)
    host.states["m2s-clearsessions.service"]["NeedDaemonReload"] = "yes"
    assert apply(host)["actions"] == [["daemon-reload"]]


def test_removed_job_is_disabled_but_cleanup_and_unmanaged_units_are_untouched(host):
    apply(host)
    for name in [JOBS.CLEANUP_TIMER, "other.timer"]:
        (Path(host.tmpdir) / name).write_text("unmanaged")
    host.params["jobs"] = []
    result = apply(host)
    assert result["actions"] == [
        ["stop", "m2s-clearsessions.timer"],
        ["disable", "m2s-clearsessions.timer"],
    ]
    assert (Path(host.tmpdir) / "m2s-clearsessions.timer").exists()
    assert not apply(host)["changed"]


def test_check_mode_predicts_creation_without_writes_or_systemctl_mutations(host):
    host.check_mode = host.files.check_mode = True
    assert apply(host)["changed"]
    assert not list(Path(host.tmpdir).glob("m2s-*"))
    assert all(command[1] in ("show", "is-enabled") for command in host.commands)


@pytest.mark.parametrize("name", ["../bad", "x/service", "cleanup-login-attempts"])
def test_invalid_names_fail_before_writing(host, name):
    host.params["jobs"][0]["name"] = name
    with pytest.raises(ModuleFailure):
        apply(host)
    assert not list(Path(host.tmpdir).glob("m2s-*"))


def test_command_failure_is_reported(host):
    host.fail_action = "start"
    with pytest.raises(ModuleFailure, match="simulated systemctl failure"):
        apply(host)


def test_unreadable_status_does_not_count_as_inactive(host):
    host.run_command = lambda args: (1, "", "DBus unavailable")
    with pytest.raises(ModuleFailure, match="Cannot read"):
        apply(host)


def test_role_renders_original_templates_for_batch_module():
    tasks = yaml.safe_load((ROLE / "tasks/scheduled_jobs.yml").read_text())
    render = next(
        t for t in tasks if t["name"] == "Render Django scheduled job definitions"
    )
    expression = render["ansible.builtin.set_fact"]["m2s_rendered_scheduled_jobs"]
    assert "scheduled-job.service.j2" in expression
    assert "scheduled-job.timer.j2" in expression
    reconcile_task = next(task for task in tasks if "m2s_scheduled_jobs" in task)
    assert (
        reconcile_task["m2s_scheduled_jobs"]["jobs"]
        == "{{ m2s_rendered_scheduled_jobs }}"
    )


def test_apt_refresh_sharing_resets_per_play_and_retains_standalone_defaults():
    play = yaml.safe_load((ANSIBLE / "playbooks/single-host.yml").read_text())[0]
    assert "m2s_share_apt_cache" not in play["vars"]
    assert play["vars"]["m2s_apt_cache_sharing_default"] is True
    reset = play["pre_tasks"][0]
    assert reset["ansible.builtin.set_fact"]["m2s_apt_cache_refreshed"] is False
    assert reset["tags"] == ["always"]
    for role in ["postgresql", "m2s-app", "nginx"]:
        tasks = yaml.safe_load(
            (ANSIBLE / "roles" / role / "tasks/main.yml").read_text()
        )
        apt_tasks = [
            t["ansible.builtin.apt"] for t in tasks if "ansible.builtin.apt" in t
        ]
        assert apt_tasks
        assert all(
            "m2s_share_apt_cache | default(m2s_apt_cache_sharing_default | default(false))"
            in t["update_cache"]
            for t in apt_tasks
        )
        assert any(
            t.get("ansible.builtin.set_fact", {}).get("m2s_apt_cache_refreshed") is True
            for t in tasks
        )


def test_deleted_enablement_symlink_is_repaired_despite_cached_enabled_state(host):
    apply(host)
    name = "m2s-clearsessions.timer"
    assert host.states[name]["UnitFileState"] == "enabled"
    host.enablement[name] = "disabled"  # External symlink removal, stale manager cache.
    assert apply(host)["actions"] == [["enable", name]]
    assert not apply(host)["changed"]


def test_removed_timer_is_disabled_despite_cached_disabled_state(host):
    apply(host)
    name = "m2s-clearsessions.timer"
    host.states[name]["UnitFileState"] = "disabled"
    host.params["jobs"] = []
    assert ["disable", name] in apply(host)["actions"]


def test_partial_enablement_response_is_an_error(host):
    apply(host)
    run = host.run_command
    host.run_command = lambda args: (
        (1, "", "cannot query enablement") if args[1] == "is-enabled" else run(args)
    )
    with pytest.raises(ModuleFailure, match="Cannot read scheduled timer enablement"):
        apply(host)


def test_check_mode_mixes_existing_and_missing_timers_on_systemd_249(host):
    apply(host)
    host.commands.clear()
    host.check_mode = host.files.check_mode = True
    host.params["jobs"].append(dict(JOB, name="aaa-new"))
    original_run = host.run_command

    def systemd_249(args):
        if args[1] == "is-enabled" and any(
            not (Path(host.tmpdir) / name).exists() for name in args[2:]
        ):
            return 1, "", "Failed to get unit file state: No such file or directory"
        return original_run(args)

    host.run_command = systemd_249
    result = apply(host)
    assert result["changed"]
    assert ["enable", "m2s-aaa-new.timer"] in result["actions"]
    assert ["start", "m2s-aaa-new.timer"] in result["actions"]
    queries = [cmd[2:] for cmd in host.commands if cmd[1] == "is-enabled"]
    assert queries == [["m2s-clearsessions.timer"]]
    assert not (Path(host.tmpdir) / "m2s-aaa-new.timer").exists()
    assert not (Path(host.tmpdir) / "m2s-aaa-new.service").exists()
    assert all(cmd[1] in ("show", "is-enabled") for cmd in host.commands)


@pytest.mark.parametrize(
    "variables, expected",
    [
        ({}, True),  # Standalone roles retain their previous refresh behavior.
        (
            {"m2s_apt_cache_sharing_default": True, "m2s_apt_cache_refreshed": True},
            False,
        ),
        (
            {
                "m2s_apt_cache_sharing_default": True,
                "m2s_apt_cache_refreshed": True,
                "m2s_share_apt_cache": False,
            },
            True,
        ),
        (
            {"m2s_apt_cache_sharing_default": True, "m2s_apt_cache_refreshed": False},
            True,
        ),
    ],
)
def test_cache_configuration_overrides_single_host_fallback(variables, expected):
    from ansible.plugins.filter.core import to_bool
    from jinja2.nativetypes import NativeEnvironment

    tasks = yaml.safe_load((ANSIBLE / "roles/postgresql/tasks/main.yml").read_text())
    expression = tasks[0]["ansible.builtin.apt"]["update_cache"]
    env = NativeEnvironment()
    env.filters["bool"] = to_bool
    assert env.from_string(expression).render(**variables) is expected


def test_single_host_examples_include_public_cache_option():
    for name in ("single_host.vars.yml.example", "single_host.yml.example"):
        example = yaml.safe_load((ANSIBLE / "group_vars" / name).read_text())
        assert example["m2s_share_apt_cache"] is True
        assert "m2s_apt_cache_refreshed" not in example


def test_dotted_existing_job_names_remain_supported(host):
    host.params["jobs"][0]["name"] = "nightly.v2"
    assert apply(host)["changed"]
    assert (Path(host.tmpdir) / "m2s-nightly.v2.timer").is_file()
    assert not apply(host)["changed"]


def test_check_diff_reports_unit_content_changes_without_writing(host):
    apply(host)
    before = (Path(host.tmpdir) / "m2s-clearsessions.timer").read_text()
    host.params["jobs"][0]["timer"] += "AccuracySec=1s\n"
    host._diff = host.check_mode = host.files.check_mode = True
    result = apply(host)
    assert result["diff"] == [
        dict(
            before_header=str(Path(host.tmpdir) / "m2s-clearsessions.timer"),
            after_header=str(Path(host.tmpdir) / "m2s-clearsessions.timer"),
            before=before,
            after=host.params["jobs"][0]["timer"],
        )
    ]
    assert (Path(host.tmpdir) / "m2s-clearsessions.timer").read_text() == before
