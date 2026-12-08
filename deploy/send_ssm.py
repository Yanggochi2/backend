"""Send the checked-out deployment script to the configured EC2 instance."""
import json
import os
import re
import shlex
import subprocess
import sys
import time
from pathlib import Path

EXECUTION_TIMEOUT = 1800
DELIVERY_TIMEOUT = 120


def aws(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["aws", "ssm", *args, "--output", "json", "--no-cli-pager"],
                          capture_output=True, text=True)


def main() -> int:
    instance = os.environ.get("EC2_INSTANCE_ID", "")
    directory = os.environ.get("EC2_DEPLOY_DIR", "")
    revision = os.environ.get("GITHUB_SHA", "")
    if not re.fullmatch(r"i-(?:[0-9a-f]{8}|[0-9a-f]{17})", instance):
        raise SystemExit("EC2_INSTANCE_ID must be an EC2 instance ID.")
    if not directory.startswith("/") or "\n" in directory or "\r" in directory:
        raise SystemExit("EC2_DEPLOY_DIR must be an absolute EC2 path.")
    if not re.fullmatch(r"[0-9a-f]{40}", revision):
        raise SystemExit("GITHUB_SHA must be a full commit SHA.")

    script = Path(__file__).with_name("ec2-deploy.sh").read_text()
    command = shlex.join(["bash", "-s", "--", revision, directory])
    parameters = json.dumps({
        "commands": [f"{command} <<'OTTUGI_SSM_DEPLOY_SCRIPT'\n{script}\nOTTUGI_SSM_DEPLOY_SCRIPT"],
        "executionTimeout": [str(EXECUTION_TIMEOUT)],
    })
    sent = aws("send-command", "--document-name", "AWS-RunShellScript", "--instance-ids", instance,
               "--timeout-seconds", str(DELIVERY_TIMEOUT), "--parameters", parameters,
               "--comment", f"Ottugi backend {revision[:12]}")
    if sent.returncode:
        raise SystemExit(sent.stderr.strip())
    command_id = json.loads(sent.stdout)["Command"]["CommandId"]
    print(f"SSM command {command_id} for {revision}", flush=True)

    deadline = time.monotonic() + EXECUTION_TIMEOUT + DELIVERY_TIMEOUT + 30
    while time.monotonic() < deadline:
        invocation = aws("get-command-invocation", "--command-id", command_id, "--instance-id", instance)
        if invocation.returncode:
            # Run Command may briefly return this before the invocation becomes visible.
            if "InvocationDoesNotExist" not in invocation.stderr:
                raise SystemExit(invocation.stderr.strip())
        else:
            data = json.loads(invocation.stdout)
            status = data["Status"]
            if status not in ("Pending", "InProgress", "Delayed", "Cancelling"):
                print(data.get("StandardOutputContent", ""), end="")
                print(data.get("StandardErrorContent", ""), end="", file=sys.stderr)
                print(f"SSM command {command_id}: {data.get('StatusDetails') or status}")
                return 0 if status == "Success" and data["ResponseCode"] == 0 else 1
        time.sleep(10)
    raise SystemExit(f"Timed out waiting for SSM command {command_id}. Check its status in Run Command.")


if __name__ == "__main__":
    sys.exit(main())
