"""The default tests never reach a real provider: the keys are replaced before .env is loaded."""
import os

for name in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY"):
    os.environ[name] = "not-a-real-key"
os.environ.pop("PROMETHEUS_MULTIPROC_DIR", None)
