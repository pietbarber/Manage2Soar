#!/usr/bin/python
"""Reconcile the application's scheduled units in one remote module call."""

import os
import re
import stat
import tempfile
from pathlib import Path

from ansible.module_utils.basic import AnsibleModule

DOCUMENTATION = r"""
module: m2s_scheduled_jobs
short_description: Reconcile Manage2Soar scheduled units and timers
description: Rendered unit files and live timer states are checked on every run.
options:
  jobs:
    description: Desired jobs with rendered service and timer definitions.
    type: list
    elements: dict
    required: true
    suboptions:
      name:
        description: Job name without the m2s prefix or unit suffix.
        type: str
        required: true
      service:
        description: Rendered service unit.
        type: str
        required: true
      timer:
        description: Rendered timer unit.
        type: str
        required: true
"""
EXAMPLES = r"""
- m2s_scheduled_jobs:
    jobs: "{{ m2s_rendered_scheduled_jobs }}"
"""
RETURN = r"""
changed_files:
  description: Managed unit filenames repaired during this run.
  type: list
  returned: always
actions:
  description: Systemd operations performed or planned in check mode.
  type: list
  returned: always
"""

UNIT_DIR = Path("/etc/systemd/system")
CLEANUP_TIMER = "m2s-cleanup-login-attempts.timer"
PROPERTIES = "Id,LoadState,ActiveState,NeedDaemonReload"


def ensure_file(module, path, content, diffs):
    """Use Ansible's atomic replacement and file-attribute handling."""
    data = content.encode("utf-8")
    before = path.read_bytes() if path.is_file() else b""
    different = path.is_symlink() or not path.is_file() or before != data
    if different and module._diff:
        diffs.append(
            dict(
                before_header=str(path),
                after_header=str(path),
                before=before.decode("utf-8", errors="replace"),
                after=content,
            )
        )
    if different and not module.check_mode:
        fd, tmp = tempfile.mkstemp(dir=module.tmpdir)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
            module.atomic_move(tmp, str(path))
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)
    # No target to inspect yet in check mode after predicting creation.
    if module.check_mode and not path.exists():
        return True
    attributes = module.load_file_common_arguments(
        {"path": str(path), "owner": "root", "group": "root", "mode": "0644"}
    )
    return module.set_fs_attributes_if_different(attributes, different)


def timer_states(module, systemctl, names):
    if not names:
        return {}
    rc, out, err = module.run_command(
        [systemctl, "show", "--no-pager", "--property=" + PROPERTIES] + names
    )
    states = {}
    for block in out.strip().split("\n\n"):
        values = dict(line.split("=", 1) for line in block.splitlines() if "=" in line)
        if values.get("Id"):
            states[values["Id"]] = values
    # systemctl can return nonzero when a new unit is not loaded yet. Never
    # interpret an auth/DBus failure or incomplete response as a stopped timer.
    missing = set(names) - set(states)
    not_found = any(v.get("LoadState") == "not-found" for v in states.values())
    if missing or (rc != 0 and not not_found):
        module.fail_json(msg="Cannot read scheduled timer states", rc=rc, stderr=err)
    return states


def timer_enablement(module, systemctl, names):
    """Read enablement from disk, not systemd's cached UnitFileState property."""
    if not names:
        return {}
    rc, out, err = module.run_command([systemctl, "is-enabled"] + names)
    values = out.splitlines()
    valid = {
        "enabled",
        "enabled-runtime",
        "linked",
        "linked-runtime",
        "disabled",
        "static",
        "indirect",
        "alias",
        "masked",
        "masked-runtime",
        "generated",
        "transient",
        "bad",
        "not-found",
    }
    # Nonzero is normal if all units are disabled or absent (new check-mode
    # installs). A partial/error response must never masquerade as enablement.
    if (
        rc not in (0, 1, 4)
        or len(values) != len(names)
        or any(v not in valid for v in values)
    ):
        module.fail_json(
            msg="Cannot read scheduled timer enablement", rc=rc, stderr=err
        )
    return dict(zip(names, values))


def reconcile(module, unit_dir=UNIT_DIR):
    jobs = module.params["jobs"]
    names = [job["name"] for job in jobs]
    if len(names) != len(set(names)) or any(
        not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", name)
        or name == "cleanup-login-attempts"
        for name in names
    ):
        module.fail_json(
            msg="Scheduled job names must be unique safe labels; cleanup is managed separately"
        )
    systemctl = module.get_bin_path("systemctl", required=True)
    changed_files, diffs = [], []
    for job in jobs:
        for suffix in ("service", "timer"):
            name = "m2s-" + job["name"] + "." + suffix
            if ensure_file(module, unit_dir / name, job[suffix], diffs):
                changed_files.append(name)
    desired = {"m2s-" + name + ".timer" for name in names}
    installed = {
        path.name
        for path in unit_dir.glob("m2s-*.timer")
        if stat.S_ISREG(path.lstat().st_mode) and path.name != CLEANUP_TIMER
    }
    removed = installed - desired
    all_timers = sorted(desired | removed)
    states = timer_states(module, systemctl, all_timers)
    actions = []

    def run(action, units=()):
        actions.append([action] + list(units))
        if not module.check_mode:
            rc, _out, err = module.run_command([systemctl, action] + list(units))
            if rc:
                module.fail_json(
                    msg="Scheduled timer reconciliation failed",
                    action=action,
                    units=list(units),
                    stderr=err,
                    changed=True,
                    changed_files=changed_files,
                    actions=actions,
                )

    # Query service definitions too: editing a service outside Ansible must not
    # leave the manager using a stale definition when the disk file matches.
    services = ["m2s-" + name + ".service" for name in names]
    service_states = timer_states(module, systemctl, services)
    if changed_files or any(
        state.get("NeedDaemonReload") == "yes"
        for state in list(states.values()) + list(service_states.values())
    ):
        run("daemon-reload")
        if not module.check_mode:
            states = timer_states(module, systemctl, all_timers)

    # Older systemd versions abort is-enabled at the first missing unit. In
    # check mode these files have only been predicted, not installed yet.
    predicted_missing = {
        name for name in desired if module.check_mode and not (unit_dir / name).exists()
    }
    enablement = timer_enablement(
        module,
        systemctl,
        [name for name in all_timers if name not in predicted_missing],
    )
    enablement.update(dict.fromkeys(predicted_missing, "disabled"))

    # Do not stop running jobs; disabling their timer prevents future triggers.
    # Removed unit files are retained, matching the previous role behavior.
    for name in sorted(removed):
        state = states[name]
        if state.get("ActiveState") not in ("inactive", "failed"):
            run("stop", [name])
        if enablement[name] in (
            "enabled",
            "enabled-runtime",
            "linked",
            "linked-runtime",
        ):
            run("disable", [name])
    for name in sorted(desired):
        state = states[name]
        if not module.check_mode and state.get("LoadState") != "loaded":
            module.fail_json(
                msg="Scheduled timer is not loadable",
                unit=name,
                state=state,
                changed=bool(changed_files or actions),
            )
        if enablement[name] != "enabled":
            run("enable", [name])
        if name in changed_files and state.get("ActiveState") in (
            "active",
            "activating",
        ):
            run("restart", [name])
        elif state.get("ActiveState") not in ("active", "activating"):
            run("start", [name])
    result = dict(
        changed=bool(changed_files or actions),
        changed_files=changed_files,
        actions=actions,
    )
    if module._diff:
        result["diff"] = diffs
    return result


def main():
    module = AnsibleModule(
        argument_spec=dict(
            jobs=dict(
                type="list",
                elements="dict",
                required=True,
                options=dict(
                    name=dict(type="str", required=True),
                    service=dict(type="str", required=True),
                    timer=dict(type="str", required=True),
                ),
            )
        ),
        supports_check_mode=True,
    )
    try:
        result = reconcile(module)
    except OSError as exc:
        module.fail_json(msg="Cannot reconcile scheduled unit files: " + str(exc))
    module.exit_json(**result)


if __name__ == "__main__":
    main()
