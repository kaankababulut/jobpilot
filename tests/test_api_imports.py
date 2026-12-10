"""The API image stays light: importing jobpilot.api (which now pulls in feedback -> companies -> site_fetch
for the webhook) must not load the LLM, embedding or mail libraries. They aren't in requirements-api.txt, so
an import of one would crash the container at start, and locally (where they are installed) only this
test notices. A subprocess, because this test session has already imported some of them."""
import json
import subprocess
import sys

from conftest import ROOT

HEAVY = ("anthropic", "onnxruntime", "tokenizers", "huggingface_hub", "numpy", "msal", "msal_extensions",
         "psycopg_pool", "pandas", "openpyxl")


def test_importing_the_api_loads_no_heavy_module():
    code = ("import json, sys; import jobpilot.api; "
            f"print(json.dumps(sorted(m for m in sys.modules if m.split('.')[0] in {list(HEAVY)!r})))")
    out = subprocess.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True, timeout=120)
    assert out.returncode == 0, out.stderr[-2000:]
    assert json.loads(out.stdout.strip().splitlines()[-1]) == []
