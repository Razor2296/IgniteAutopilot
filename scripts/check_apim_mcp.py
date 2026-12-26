"""Verify the deployed main revision and the project's APIM agent without starting a run."""

import argparse
import asyncio
import json
import shutil
import subprocess
import sys
from pathlib import Path
from uuid import UUID

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app"))

from mcp_servers.shared import ide_client  # noqa: E402


def verify_revision():
    """Require the main SHA on the ready, single-revision Container App."""
    env = yaml.safe_load((ROOT / ".github/workflows/deploy-aca.yml").read_text(encoding="utf-8"))["env"]
    sha = subprocess.check_output(
        ["git", "ls-remote", "--exit-code", "origin", "refs/heads/main"], cwd=ROOT, text=True, timeout=30,
    ).split()[0]
    az = shutil.which("az")
    if not az:
        raise RuntimeError("Azure CLI is required to verify the deployed revision.")
    deployed = json.loads(subprocess.check_output([
        az, "containerapp", "show", "--subscription", env["AZURE_SUBSCRIPTION_ID"],
        "-g", env["RESOURCE_GROUP"], "-n", env["CONTAINER_APP_NAME"], "--only-show-errors",
        "--query", "properties.{ready:latestReadyRevisionName,latest:latestRevisionName,"
        "mode:configuration.activeRevisionsMode,image:template.containers[0].image}", "-o", "json",
    ], text=True, timeout=60))
    image = f"{env['ACR_LOGIN_SERVER']}/{env['IMAGE_NAME']}:{sha}"
    if (deployed["mode"] != "Single" or not deployed["ready"] or deployed["ready"] != deployed["latest"]
            or deployed["image"] != image):
        raise RuntimeError("Container Apps is not serving the current main image. Stop the test.")
    return sha


async def probe(reference=None):
    """Use the authenticated APIM connection only. Never submit a task or a decision."""
    servers = json.loads((ROOT / ".cursor/mcp.json").read_text(encoding="utf-8"))["mcpServers"]
    if servers["ignite-autopilot"]["url"] != ide_client.AGENT_URL:
        raise RuntimeError("Cursor and the trusted APIM agent must use the same endpoint.")
    ide_client.get_settings()
    headers = {"X-Autopilot-Token": ide_client.get_secret(ide_client.CLOUD_ENV),
               "Ocp-Apim-Subscription-Key": ide_client.get_secret(ide_client.APIM_ENV)}
    if not all(headers.values()):
        raise RuntimeError("APIM credentials unavailable. Check Azure sign-in and Key Vault.")
    async with asyncio.timeout(120), ide_client.remote(headers) as client:
        tools = {tool.name for tool in (await client.list_tools()).tools}
        required = {"upload_file", "start_task", "get_task", "reconciliation_status", "decide_task"}
        if not required.issubset(tools):
            raise RuntimeError("The APIM agent is missing reconciliation tools.")
        arguments = {"reconciliation_id": str(reference)} if reference else {"limit": 1}
        result = await client.call_tool("reconciliation_status", arguments)
        if result.is_error:
            raise RuntimeError("APIM could not retrieve reconciliation status.")
        rows = json.loads(result.content[0].text)["runs"]
        if not isinstance(rows, list):
            raise RuntimeError("Unexpected APIM status response.")
        if reference:
            row, = rows
            if row["id"] != str(reference) or row["is_test"] is not True:
                raise RuntimeError("APIM did not return the expected test proposal.")
            print(f"Test {reference}  {row['status']}  matched={row['matched']}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--test-id", type=UUID)
    args = parser.parse_args()
    try:
        revision = verify_revision()
        asyncio.run(probe(args.test_id))
    except Exception as exc:
        # SDK errors may include response bodies. Never print credentials or customer records.
        sys.exit(f"APIM check failed ({type(exc).__name__}). Stop here. Do not use the local MCP.")
    print(f"APIM MCP OK  main={revision}")
