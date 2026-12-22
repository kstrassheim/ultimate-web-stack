"""Guards for the repository bootstrap scripts (``init.sh`` / ``init.ps1``).

Issue #171: the OpenTofu migration (#136) renamed the apply entry points to
``tofu_apply.sh`` / ``tofu_apply.cmd``, but left the two bootstrap scripts
calling an ``apply`` script that never existed, and running ``terraform init``
in a project that is managed by OpenTofu.

Two failure modes are guarded here:

1. The bootstrap scripts called a script that does not exist in the repository,
   so a fresh clone aborted at that line -- the frontend build and the backend
   virtualenv setup never ran.
2. ``terraform init`` rewrites the provider addresses in
   ``.terraform.lock.hcl`` to ``registry.terraform.io`` and cannot read the
   OpenTofu-encrypted state -- an unreviewed tool migration committed as a
   side effect of running the setup script.

The scripts live at the repository root, so the tests here read them from
``../`` relative to this file rather than from the backend package.
"""

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent

# A referenced script, e.g. "./tofu_apply.sh" or ".\\tofu_apply.cmd".
_SCRIPT_REF = re.compile(r"(?:\./|\\)([A-Za-z0-9_.-]+\.(?:sh|cmd))")

# A HashiCorp Terraform invocation at the start of a command. Matched on the
# command position only: "terraform.config.json" is a file name, not a call.
_TERRAFORM_CALL = re.compile(r"(?m)^\s*terraform\b")

# A provider source address in the lock file, e.g.
#   provider "registry.opentofu.org/hashicorp/azurerm" {
_PROVIDER_SOURCE = re.compile(r'(?m)^\s*provider\s+"(?P<source>[^"]+)"')

# The registry a provider source address points at. Anchored at the start of
# the address, so "registry.opentofu.org" matches the OpenTofu registry and
# nothing else -- a bare substring test would also match any address that
# merely mentions the registry somewhere.
_OPENTOFU_REGISTRY = re.compile(r"^registry\.opentofu\.org/")
_TERRAFORM_REGISTRY = re.compile(r"^registry\.terraform\.io/")


def _code(text):
    """Return the script body without its comment lines.

    Comments are dropped on purpose: the scripts document *why* OpenTofu is
    used and name ``terraform init`` while doing so, and the assertions below
    are about what the scripts execute, not about what they explain.
    """
    lines = []
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("#"):
            continue
        lines.append(line)
    return "\n".join(lines)


def _script(name):
    return REPO_ROOT / name


def test_init_sh_runs_tofu_not_terraform():
    code = _code(_script("init.sh").read_text(encoding="utf-8"))
    assert "tofu init" in code, "init.sh must initialize with OpenTofu"
    assert not _TERRAFORM_CALL.search(code), (
        "init.sh must not run HashiCorp Terraform: the state is encrypted with "
        "the OpenTofu azure_vault key provider and `terraform init` rewrites "
        "the provider addresses in .terraform.lock.hcl"
    )


def test_init_ps1_runs_tofu_not_terraform():
    code = _code(_script("init.ps1").read_text(encoding="utf-8"))
    assert "tofu init" in code, "init.ps1 must initialize with OpenTofu"
    assert not _TERRAFORM_CALL.search(code), (
        "init.ps1 must not run HashiCorp Terraform: the state is encrypted with "
        "the OpenTofu azure_vault key provider and `terraform init` rewrites "
        "the provider addresses in .terraform.lock.hcl"
    )


def test_init_sh_calls_the_existing_apply_entry_point():
    code = _code(_script("init.sh").read_text(encoding="utf-8"))
    assert "./tofu_apply.sh" in code, "init.sh must call the repo's tofu_apply.sh"
    assert "./apply.sh" not in code, (
        "init.sh must not call apply.sh -- no such file exists in the repository"
    )


def test_init_ps1_calls_the_existing_apply_entry_point():
    code = _code(_script("init.ps1").read_text(encoding="utf-8"))
    assert ".\\tofu_apply.cmd" in code, (
        "init.ps1 must call the repo's tofu_apply.cmd"
    )
    assert ".\\apply.cmd" not in code, (
        "init.ps1 must not call apply.cmd -- no such file exists in the repository"
    )


def test_every_script_called_by_the_bootstrap_scripts_exists():
    """The bug class of #171: a bootstrap script calling a missing script."""
    for bootstrap in ("init.sh", "init.ps1"):
        code = _code(_script(bootstrap).read_text(encoding="utf-8"))
        for referenced in _SCRIPT_REF.findall(code):
            target = REPO_ROOT / referenced
            assert target.is_file(), (
                f"{bootstrap} calls '{referenced}', which does not exist in the "
                "repository root"
            )


def test_apply_entry_points_run_tofu():
    for entry_point in ("tofu_apply.sh", "tofu_apply.cmd"):
        code = _code(_script(entry_point).read_text(encoding="utf-8"))
        assert "tofu apply" in code, f"{entry_point} must apply with OpenTofu"
        assert not _TERRAFORM_CALL.search(code), (
            f"{entry_point} must not run Terraform"
        )


def test_lock_file_pins_the_opentofu_registry():
    lock = _script(".terraform.lock.hcl").read_text(encoding="utf-8")
    sources = [match.group("source") for match in _PROVIDER_SOURCE.finditer(lock)]
    assert sources, "the provider lock file must list provider source addresses"
    assert any(_OPENTOFU_REGISTRY.match(source) for source in sources), (
        "the provider lock file must pin the OpenTofu registry"
    )
    assert not any(_TERRAFORM_REGISTRY.match(source) for source in sources), (
        "the provider lock file must not pin the HashiCorp Terraform registry -- "
        "that only happens if `terraform init` ran in this checkout"
    )
