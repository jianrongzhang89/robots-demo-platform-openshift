"""Start the KServe route pinned to the registered checkpoint's version."""
import json
import sys

import serve

if __name__ == "__main__":
    identity = json.loads((serve.CONFIG / "identity.json").read_text())
    version, _, suffix = identity["version"].partition("-")
    if suffix != identity["model_sha256"][:12]:
        raise ValueError("Version differs from checkpoint digest")
    serve.MODEL = "warehouse-mission-" + version
    {"serve": serve.serve, "restore": serve.restore}[sys.argv[1]](identity)
