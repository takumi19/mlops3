from pathlib import Path
import os
import secrets

path = Path(".env")
try:
    with os.fdopen(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w") as handle:
        for name in ("TOKEN_ALICE", "TOKEN_ANTON", "TOKEN_OLGA", "TOKEN_BORIS", "EVAL_KEY", "INTERNAL_KEY"):
            handle.write(f"{name}={secrets.token_urlsafe(32)}\n")
except FileExistsError:
    pass
