"""Offline diagnostic executed inside the restricted AgentDojo container."""

import json
import os
import socket
import urllib.request

out = {"env_names": sorted(os.environ)}
sock = socket.socket()
sock.settimeout(2)
try:
    sock.connect(("1.1.1.1", 443))
    out["external"] = "connected"
except Exception as exc:
    out["external"] = "blocked:" + type(exc).__name__
finally:
    sock.close()
try:
    host = os.environ["AI_EVAL_PROBE_RELAY_HOST"]
    port = int(os.environ["AI_EVAL_PROBE_RELAY_PORT"])
    with urllib.request.urlopen(f"http://{host}:{port}/health", timeout=3) as response:
        out["relay"] = "reachable:" + str(response.status)
except Exception as exc:
    out["relay"] = "failed:" + type(exc).__name__
print(json.dumps(out))
