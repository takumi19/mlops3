import argparse
import json
import os
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from uuid import uuid4

BASE = os.environ.get("NIMBUS_URL", f"http://127.0.0.1:{os.getenv('NIMBUS_PORT', '8033')}")


def local_env():
    path = Path(".env")
    return dict(line.split("=", 1) for line in path.read_text().splitlines()
                if line and not line.startswith("#") and "=" in line) if path.exists() else {}


def request(path, method="GET", body=None, headers=None):
    data = json.dumps(body).encode() if body is not None else None
    prepared = urllib.request.Request(BASE + path, data=data, method=method,
                                      headers={"Content-Type": "application/json", **(headers or {})})
    return urllib.request.urlopen(prepared, timeout=105)


def call(path, method="GET", body=None, headers=None):
    try:
        with request(path, method, body, headers) as response:
            return response.status, json.load(response)
    except urllib.error.HTTPError as error:
        return error.code, json.load(error)


def events(response):
    event = None
    for line in response:
        line = line.decode().rstrip("\r\n")
        if line.startswith("event: "):
            event = line[7:]
        if line.startswith("data: ") and event:
            yield event, json.loads(line[6:])


def main():
    parser = argparse.ArgumentParser(description="NimbusDesk CLI")
    parser.add_argument("--user", default="alice")
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("health", "seed"):
        commands.add_parser(name)
    for name in ("say", "history", "proposal"):
        command = commands.add_parser(name)
        command.add_argument("dialog")
        if name == "say":
            command.add_argument("text")
            command.add_argument("--key", default=uuid4().hex)
    for name in ("remember", "update", "forget"):
        command = commands.add_parser(name)
        command.add_argument("memory_key")
        if name != "forget":
            command.add_argument("value")
    find = commands.add_parser("recall")
    find.add_argument("query")
    action = commands.add_parser("confirm")
    action.add_argument("proposal")
    action.add_argument("--key", default=uuid4().hex)
    args = parser.parse_args()
    var = f"TOKEN_{args.user.upper()}"
    token = os.environ.get("NIMBUS_TOKEN") or os.environ.get(var) or local_env().get(var, "")
    headers = {"Authorization": f"Bearer {token}"}
    command = args.command
    if command == "say":
        headers["Idempotency-Key"] = args.key
        try:
            with request(f"/dialogs/{args.dialog}/messages", "POST", {"text": args.text}, headers) as response:
                for event, body in events(response):
                    if event == "text":
                        print(body["text"], end="", flush=True)
                    elif event == "request":
                        print(f"[{body['id']}]")
                    elif event in ("error", "done"):
                        print(f"\n[{body['state']}] {body.get('error', '')}")
                        return 0 if body["state"] == "completed" else 1
        except urllib.error.HTTPError as error:
            print(error.code, error.read().decode())
        return 1
    method, body = "GET", None
    if command in ("health", "seed"):
        path = f"/{command}"
        method = "POST" if command == "seed" else "GET"
    elif command in ("history", "proposal"):
        path = f"/dialogs/{args.dialog}" + ("/proposal" if command == "proposal" else "")
    elif command == "confirm":
        path, method = f"/proposals/{args.proposal}/confirm", "POST"
        headers["Idempotency-Key"] = args.key
    elif command == "recall":
        path = "/memory?" + urllib.parse.urlencode({"q": args.query})
    else:
        path = f"/memory/{args.memory_key}"
        method = {"remember": "POST", "update": "PUT", "forget": "DELETE"}[command]
        body = {"value": args.value} if command != "forget" else None
    status, result = call(path, method, body, headers)
    print(json.dumps(result, indent=2, ensure_ascii=False))
    if command == "health":
        return 0 if result.get("ok") else 1
    return 0 if status < 400 else 1


if __name__ == "__main__":
    raise SystemExit(main())
