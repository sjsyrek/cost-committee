# cost-committee

A Claude Code plugin for the `sjsyrek` marketplace. Specialist agents work out what an application costs to run (usage-billed dependencies, compute, data and storage, paid seats, and the cost that inefficient code drives up) and report where it could cost less. Rule above all others: no number without a source.

Status: in development, not yet released. The spec is rev 10; see the CHANGELOG for progress.

## Development

The plugin's scripts are Python 3.9+ standard library only. Dev tools live in a local virtualenv:

```
python3 -m venv .venv
.venv/bin/pip install jsonschema ruff mypy
.venv/bin/python -m unittest discover -s tests
.venv/bin/ruff check . && .venv/bin/mypy scripts tests
```

No environment variables are required.

## License

MIT
