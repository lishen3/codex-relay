# Contributing to `codex-relay`

Thank you for contributing!

## Local Setup

```bash
pip install -e ".[dev]"
pytest -v -p no:cacheprovider tests/
```

## Guidelines

- Keep desktop drivers modular under `src/codex_relay/drivers/` implementing `RelayDriver`.
- Never hardcode personal filesystem paths, credentials, or tokens in code, tests, or examples.
- All new features must include deterministic offline tests using `MockDesktopDriver` or temporary rollout JSONL fixtures.
- Preserve safety guardrails: never interrupt an actively generating Codex turn and never silently swallow verification failures.
