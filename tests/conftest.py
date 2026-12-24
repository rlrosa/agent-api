import os

os.environ.setdefault("API_KEY", "test-secret-key")
os.environ.setdefault("ALLOW_MOCK_AGENT", "1")

# A developer's own Claude token must never reach a test. Tests that need one set a made-up value.
os.environ.pop("CLAUDE_CODE_OAUTH_TOKEN", None)
