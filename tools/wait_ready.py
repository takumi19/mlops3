"""Allow Compose services to start before seed or tests."""
import argparse
import json
import os
import time
from urllib.request import urlopen

parser = argparse.ArgumentParser()
parser.add_argument("--llm", action="store_true")
args = parser.parse_args()
port = os.getenv("NIMBUS_PORT", "8033")
timeout = int(os.getenv("NIMBUS_READY_TIMEOUT", "600" if args.llm else "90"))
deadline = time.monotonic() + timeout
waiting_for = "NimbusDesk API"
while time.monotonic() < deadline:
    try:
        with urlopen(f"http://127.0.0.1:{port}/health", timeout=5) as response:
            state = json.load(response)
        if state["ok"]:
            if not args.llm or state["llm"]:
                break
            if waiting_for != "LLM endpoint":
                print("Waiting for the LLM endpoint...", flush=True)
            waiting_for = "LLM endpoint"
    except OSError:
        pass
    time.sleep(2)
else:
    raise SystemExit(f"{waiting_for} unavailable after {timeout}s. Check the Compose logs for this project.")
