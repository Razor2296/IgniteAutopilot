"""Select deployment targets on main and publish Neon independently of the MCP image."""

import os
import subprocess
import sys
from pathlib import Path

try:
    from psycopg.conninfo import conninfo_to_dict
except ImportError:  # The scope step runs before installing deployment dependencies.
    conninfo_to_dict = None

PROJECT = Path("app/dbt_objects")
NEON = "app/dbt_objects/models/conciliacion_pagos/neon/"
RULES = "app/dbt_objects/macros/conciliacion_pagos/instalar_reglas_flujo_neon.sql"


def targets(paths):
    """Only standalone Neon SQL changes can skip rebuilding the client."""
    neon = mcp = False
    for path in paths:
        if path == RULES or (path.startswith(NEON) and path.endswith(".sql")):
            neon = True
        elif path.startswith(("docs/", "app/tests/", "app/dbt_objects/tests/")) or path.endswith(".md"):
            continue
        else:
            mcp = True
            if path.startswith((NEON, "app/dbt_objects/macros/", "app/dbt_objects/dbt_project.yml",
                                "app/dbt_objects/profiles.yml", "scripts/ci/neon_release.py")):
                neon = True
    return neon, mcp


def scope():
    """A manual image rollback must never republish old rules."""
    before = os.environ.get("BEFORE")
    if os.environ.get("NEON_ONLY") == "true":
        neon, mcp = True, False
    elif not before:
        neon, mcp = False, True
    elif not before.strip("0"):
        neon, mcp = True, True
    else:
        paths = subprocess.check_output(["git", "diff", "--no-renames", "--name-only", "-z", before, "HEAD"])
        neon, mcp = targets(os.fsdecode(paths).rstrip("\0").split("\0"))
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
        print(f"neon={str(neon).lower()}\nmcp={str(mcp).lower()}", file=output)


def publish():
    """Deploy only the current main commit. Never pass credentials as dbt arguments."""
    if not conninfo_to_dict or os.environ.get("GITHUB_ACTIONS") != "true":
        raise SystemExit("The Neon release requires the GitHub Actions deployment environment.")
    head = subprocess.check_output(["git", "ls-remote", "origin", "refs/heads/main"], text=True).split()[0]
    if os.environ["GITHUB_REF"] != "refs/heads/main" or head != os.environ["GITHUB_SHA"]:
        raise SystemExit("Only the current main revision can publish Neon rules.")
    url = subprocess.check_output([
        "az", "keyvault", "secret", "show", "--vault-name", os.environ["KEY_VAULT_NAME"],
        "--name", "AUTOPILOT-DATABASE-URL", "--query", "value", "-o", "tsv",
    ], text=True).strip()
    options = conninfo_to_dict(url)
    env = dict(os.environ, DBT_NEON_HOST=options["host"], DBT_NEON_PORT=options.get("port", "5432"),
               DBT_NEON_USER=options["user"], DBT_NEON_PASSWORD=options["password"],
               DBT_NEON_DBNAME=options["dbname"], DBT_NEON_SSLMODE=options.get("sslmode", "require"),
               DBT_SEND_ANONYMOUS_USAGE_STATS="false")
    masked = options["password"].replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
    print(f"::add-mask::{masked}", flush=True)
    common = ["--profiles-dir", ".", "--target", "neon"]
    for args in (
        ["test", "--select", "test_type:unit"],
        ["run", "--select", "config.materialized:view"],
        ["run", "--select", "config.materialized:reconciliation_request", "--vars", "publish_reconciliation_rules: true"],
    ):
        subprocess.run(["dbt", *args, *common], cwd=PROJECT, env=env, check=True)


if __name__ == "__main__":
    {"scope": scope, "publish": publish}[sys.argv[1]]()
