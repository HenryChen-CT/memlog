import json
import sys

print(json.dumps({"type": "heartbeat"}), flush=True)
sys.exit(1)
