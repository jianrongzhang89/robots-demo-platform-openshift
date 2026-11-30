"""Start the registered candidate on its separate KServe prediction path."""
import json
import sys

import serve

if __name__ == "__main__":
    serve.MODEL = "warehouse-mission-v2"
    identity = json.loads((serve.CONFIG / "identity.json").read_text())
    {"serve": serve.serve, "restore": serve.restore}[sys.argv[1]](identity)
