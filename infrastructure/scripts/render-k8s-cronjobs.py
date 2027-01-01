"""Render the standalone Kubernetes CronJob manifest to standard output."""

from pathlib import Path

import yaml
from jinja2 import Environment, FileSystemLoader, StrictUndefined, select_autoescape

ANSIBLE = Path(__file__).resolve().parents[1] / "ansible"


def render_manifest():
    with (ANSIBLE / "scheduled-jobs.yml").open() as catalog:
        jobs = yaml.safe_load(catalog)
    environment = Environment(
        loader=FileSystemLoader(ANSIBLE / "roles/gke-deploy/templates"),
        undefined=StrictUndefined,
        autoescape=select_autoescape(
            enabled_extensions=("html", "htm", "xml"),
            default_for_string=False,
            default=False,
        ),
        trim_blocks=True,
        keep_trailing_newline=True,
    )
    # The standalone branch omits the Ansible suspend flag.
    environment.filters["bool"] = bool
    return environment.get_template("k8s-cronjobs.yml.j2").render(
        standalone=True,
        scheduled_jobs=jobs,
        gke_namespace="default",
        gke_image_name="gcr.io/skyline-soaring-storage/skylinesoaring",
        gke_computed_image_tag="latest",
        gke_secret_name="manage2soar-env",
        gke_gcp_credentials_path="/app/gcp-credentials.json",
        gke_gcp_credentials_filename="gcp-credentials.json",
        gke_gcp_sa_secret_name="gcp-sa-key",
    )


if __name__ == "__main__":
    print(render_manifest(), end="")
