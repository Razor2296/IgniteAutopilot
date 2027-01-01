"""Read-only APIM smoke test using Python's standard library, Git and Azure CLI."""

import argparse
import http.client
import json
import os
import re
import shutil
import subprocess
import sys
from contextlib import closing
from pathlib import Path
from urllib.parse import urlsplit
from uuid import UUID

ROOT = Path(__file__).resolve().parents[1]
ENDPOINT = "https://ignite-autopilot-apim.azure-api.net/autopilot/mcp/agent"


def deployment():
    """Read only the simple scalar deployment settings from the release workflow."""
    workflow = (ROOT / ".github/workflows/deploy-aca.yml").read_text(encoding="utf-8")
    block = workflow.split("\nenv:\n", 1)[1].split("\njobs:", 1)[0]
    return dict(re.findall(r"^  ([A-Z_]+): ([a-zA-Z0-9.-]+)$", block, re.MULTILINE))


def azure(*args):
    """Capture the CLI response without sending secret values to the console."""
    az = shutil.which("az")
    if not az:
        raise RuntimeError("Azure CLI is unavailable.")
    return subprocess.check_output([az, *args, "--only-show-errors"], text=True, timeout=60).strip()


def latest_release(sha):
    """Find the latest first-parent main commit that changed ACA deployment inputs."""
    if not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise RuntimeError("Invalid main SHA.")
    subprocess.check_output(["git", "fetch", "--quiet", "--no-tags", "origin", sha], cwd=ROOT, timeout=60)
    workflow = subprocess.check_output(
        ["git", "show", f"{sha}:.github/workflows/deploy-aca.yml"], cwd=ROOT, text=True, timeout=15,
    )
    filters = re.findall(r'^      - "([^"]+)"$', workflow.split("  workflow_dispatch:", 1)[0], re.MULTILINE)
    if "app/**" not in filters or "Dockerfile" not in filters:
        raise RuntimeError("Cannot verify the current main deployment filters.")
    paths = [":(exclude,glob)" + item[1:] if item.startswith("!") else ":(glob)" + item for item in filters]
    return subprocess.check_output(
        ["git", "log", "--first-parent", "-1", "--format=%H", sha, "--", *paths], cwd=ROOT, text=True, timeout=30,
    ).strip()


def verify_revision(env):
    """Require the latest main release on the ready, single-revision Container App."""
    sha = subprocess.check_output(
        ["git", "ls-remote", "--exit-code", "origin", "refs/heads/main"], cwd=ROOT, text=True, timeout=30,
    ).split()[0]
    deployed = json.loads(azure(
        "containerapp", "show", "--subscription", env["AZURE_SUBSCRIPTION_ID"],
        "-g", env["RESOURCE_GROUP"], "-n", env["CONTAINER_APP_NAME"],
        "--query", "properties.{ready:latestReadyRevisionName,latest:latestRevisionName,"
        "mode:configuration.activeRevisionsMode,image:template.containers[0].image}", "-o", "json",
    ))
    prefix = f"{env['ACR_LOGIN_SERVER']}/{env['IMAGE_NAME']}:"
    if deployed["mode"] != "Single" or not deployed["ready"] or deployed["ready"] != deployed["latest"]:
        raise RuntimeError("Container Apps is not serving the current main image.")
    if deployed["image"] != prefix + sha:
        tag = deployed["image"].removeprefix(prefix)
        if not deployed["image"].startswith(prefix) or not re.fullmatch(r"[0-9a-f]{40}", tag) or tag != latest_release(sha):
            raise RuntimeError("Container Apps is not serving the current main image.")
        return tag
    return sha


def credentials(env):
    """Read current service credentials from Key Vault. Never load a personal approval token."""
    profile = json.loads((ROOT / ".cursor/mcp.json").read_text(encoding="utf-8"))["mcpServers"]["ignite-autopilot"]
    if profile.get("type") != "http" or profile.get("url") != ENDPOINT:
        raise RuntimeError("Cursor must use the trusted APIM agent.")
    registry = json.loads((ROOT / "app/config/modules.json").read_text(encoding="utf-8"))
    names = registry["settings"]["secret_vault_names"]
    headers = {}
    for header, variable in (("X-Autopilot-Token", "AUTOPILOT_MCP_AUTH"),
                             ("Ocp-Apim-Subscription-Key", "AUTOPILOT_APIM_AUTOPILOT_KEY")):
        if profile["headers"][header] != "$" + "{env:" + variable + "}":
            raise RuntimeError("Unexpected Cursor credential binding.")
        key = "AUTOPILOT_CLOUD_TOKEN" if header == "X-Autopilot-Token" else variable
        headers[header] = azure("keyvault", "secret", "show", "--vault-name", env["KEY_VAULT_NAME"],
                                "--subscription", env["AZURE_SUBSCRIPTION_ID"], "--name", names[key],
                                "--query", "value", "-o", "tsv")
        if not headers[header]:
            raise RuntimeError("Missing APIM credentials.")
    return headers


def rpc(headers, method, params, sequence=None):
    """Send one MCP message over HTTPS without redirects, retries or alternate endpoints."""
    endpoint = urlsplit(ENDPOINT)
    payload = {"jsonrpc": "2.0", "method": method, "params": params}
    if sequence is not None:
        payload["id"] = sequence
    with closing(http.client.HTTPSConnection(endpoint.hostname, timeout=120)) as connection:
        connection.request("POST", endpoint.path, json.dumps(payload), headers)
        with connection.getresponse() as response:
            if response.status not in (200, 202):
                raise RuntimeError(f"APIM returned HTTP {response.status}.")
            if method == "initialize" and response.getheader("Mcp-Session-Id"):
                headers["Mcp-Session-Id"] = response.getheader("Mcp-Session-Id")
            if sequence is None:
                return None
            if response.headers.get_content_type() == "text/event-stream":
                for line in response:
                    if line.startswith(b"data:") and line[5:].strip():
                        message = json.loads(line[5:])
                        if message.get("id") == sequence:
                            break
                else:
                    raise RuntimeError("APIM closed the event stream without a result.")
            else:
                message = json.load(response)
            if message.get("id") != sequence or "result" not in message:
                raise RuntimeError(f"MCP failed at {method}.")
            return message["result"]


def probe(auth, reference=None):
    """Check tool discovery and status. Never start, cancel or approve a reconciliation."""
    headers = {**auth, "Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
    info = rpc(headers, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                      "clientInfo": {"name": "apim-check", "version": "1"}}, 1)
    headers["MCP-Protocol-Version"] = info["protocolVersion"]
    rpc(headers, "notifications/initialized", {})
    tools = {item["name"] for item in rpc(headers, "tools/list", {}, 2)["tools"]}
    if not {"upload_file", "start_task", "get_task", "reconciliation_status", "decide_task"}.issubset(tools):
        raise RuntimeError("Missing APIM reconciliation tools.")
    arguments = {"reconciliation_id": str(reference)} if reference else {"limit": 1}
    result = rpc(headers, "tools/call", {"name": "reconciliation_status", "arguments": arguments}, 3)
    if result.get("isError"):
        raise RuntimeError("APIM could not retrieve reconciliation status.")
    rows = json.loads(result["content"][0]["text"])["runs"]
    if not isinstance(rows, list):
        raise RuntimeError("Unexpected APIM status response.")
    if reference:
        row, = rows
        if row["id"] != str(reference) or row["is_test"] is not True:
            raise RuntimeError("Unexpected reconciliation reference.")
        print(f"Test {reference}  {row['status']}  matched={row['matched']}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--test-id", type=UUID)
    parser.add_argument("--open-cursor", action="store_true", help="Launch a fresh Cursor process after verification.")
    args = parser.parse_args()
    try:
        settings = deployment()
        revision = verify_revision(settings)
        auth = credentials(settings)
        probe(auth, args.test_id)
        print(f"APIM MCP OK  main={revision}")
        if args.open_cursor:
            cursor = shutil.which("cursor")
            if not cursor:
                raise RuntimeError("Cursor CLI is unavailable.")
            child = dict(os.environ, AUTOPILOT_MCP_AUTH=auth["X-Autopilot-Token"],
                         AUTOPILOT_APIM_AUTOPILOT_KEY=auth["Ocp-Apim-Subscription-Key"])
            subprocess.run([cursor, "."], cwd=ROOT, env=child, check=True)
    except Exception as exc:
        reason = str(exc) if type(exc) is RuntimeError else type(exc).__name__
        sys.exit(f"APIM check failed ({reason}). Do not use the local MCP.")
