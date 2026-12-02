#!/usr/bin/python
"""Batch only the Rspamd role's static local.d files, not live authorization maps."""

import os
import tempfile
from pathlib import Path

from ansible.module_utils.basic import AnsibleModule

DOCUMENTATION = r"""
module: m2s_rspamd_config
short_description: Reconcile the Rspamd role's static configuration files
description: Checks content and permissions on every run without touching generated maps.
options:
  files:
    description: Rendered static file definitions.
    type: list
    elements: dict
    required: true
    suboptions:
      name:
        description: Allowed static configuration basename.
        type: str
        required: true
      content:
        description: Rendered UTF-8 content.
        type: str
        required: true
"""
EXAMPLES = r"""
- m2s_rspamd_config:
    files: "{{ m2s_rspamd_config_files }}"
"""
RETURN = r"""
changed_files:
  description: Repaired static configuration basenames.
  type: list
  returned: always
"""

DIRECTORY = Path("/etc/rspamd/local.d")
ALLOWED = (
    "worker-proxy.inc",
    "actions.conf",
    "milter_headers.conf",
    "settings.conf",
    "replies.conf",
    "whitelist.conf",
    "multimap.conf",
    "neural.conf",
    "greylist.conf",
    "ratelimit.conf",
    "rspamd_update.conf",
)


def reconcile(module, directory=DIRECTORY):
    files = module.params["files"]
    names = [item["name"] for item in files]
    if len(names) != len(set(names)) or any(name not in ALLOWED for name in names):
        module.fail_json(
            msg="Only unique Rspamd static configuration files are allowed"
        )
    changed_files, diffs = [], []
    for item in files:
        path = directory / item["name"]
        try:
            before = path.read_bytes() if path.is_file() else b""
            after = item["content"].encode("utf-8")
            content_changed = path.is_symlink() or not path.is_file() or before != after
            if content_changed and module._diff:
                diffs.append(
                    dict(
                        before_header=str(path),
                        after_header=str(path),
                        before=before.decode("utf-8", errors="replace"),
                        after=item["content"],
                    )
                )
            if content_changed and not module.check_mode:
                fd, temporary = tempfile.mkstemp(dir=module.tmpdir)
                try:
                    with os.fdopen(fd, "wb") as handle:
                        handle.write(after)
                    # copy(follow=false) replaces the link without inheriting
                    # the target's ownership through atomic_move's stat call.
                    if path.is_symlink():
                        path.unlink()
                    module.atomic_move(temporary, str(path))
                finally:
                    if os.path.exists(temporary):
                        os.unlink(temporary)
            changed = content_changed
            if not (module.check_mode and not path.exists()):
                attrs = dict(path=str(path), mode="0644")
                # Match the prior copy tasks: unspecified ownership preserves
                # existing metadata; only replies.conf explicitly belongs to rspamd.
                if item["name"] == "replies.conf":
                    attrs.update(owner="_rspamd", group="_rspamd")
                attributes = module.load_file_common_arguments(attrs)
                metadata_diff = {}
                changed = module.set_fs_attributes_if_different(
                    attributes, changed, diff=metadata_diff
                )
                if module._diff and metadata_diff:
                    diffs.append(
                        dict(
                            metadata_diff,
                            before_header=str(path),
                            after_header=str(path),
                        )
                    )
            if changed:
                changed_files.append(item["name"])
        except OSError as exc:
            module.fail_json(
                msg="Cannot reconcile Rspamd configuration: " + str(exc),
                changed=bool(changed_files),
                changed_files=changed_files,
            )
    result = dict(changed=bool(changed_files), changed_files=changed_files)
    if module._diff:
        result["diff"] = diffs
    return result


def main():
    module = AnsibleModule(
        argument_spec=dict(
            files=dict(
                type="list",
                elements="dict",
                required=True,
                options=dict(
                    name=dict(type="str", required=True, choices=list(ALLOWED)),
                    content=dict(type="str", required=True),
                ),
            )
        ),
        supports_check_mode=True,
    )
    module.exit_json(**reconcile(module))


if __name__ == "__main__":
    main()
