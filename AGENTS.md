# nano-node-mcp

A read-only [Model Context Protocol](https://modelcontextprotocol.io) server that exposes a nano node's JSON RPC to AI clients such as Claude Code and Claude Desktop. It is published on PyPI as `nano-mcp`, and users run it with `uvx nano-mcp`.

## Read-only is the core guarantee

The server must never change node or ledger state, or touch private keys or funds.

- Every RPC action the server sends must be on an explicit allowlist. Anything not on the list is refused.
- These actions never go on the allowlist:
  - any action gated by `enable_control` (the node's `rpc_control_impl_set` in `nano/rpc/rpc_dispatcher.cpp`), plus `stats` with `type=objects`
  - wallet and signing actions, actions that create or expand private keys (such as `key_create`, `key_expand` and `deterministic_key`), and actions that generate work. Actions that only read public data, such as `account_key` and `work_validate`, are allowed.
  - actions that change state without a control gate, such as `process`, `republish`, `block_confirm`, `bootstrap`, `bootstrap_any`, `bootstrap_lazy` and `keepalive`
- A new node RPC action stays denied until someone reviews it and adds it to the allowlist on purpose.

## Node knowledge

`nano_mcp/reference.py` and the explanations the server adds to results tell the model what the node's figures mean, and the model trusts them. Check every statement against the node source before adding or changing it, list the files in the topic's `sources`, and leave out anything the field names or the model's general knowledge of nano already cover.

## Checks

`.github/workflows/ci.yml` runs on every pull request and on pushes to `main`. Its `check` job builds the sdist and wheel, runs `twine check --strict` on them, then installs the package with its `test` extra and runs `pytest`. `check` is a required status check on `main`, so renaming or splitting the job needs an admin to update the branch protection. The `test-windows` job runs `pytest` on Windows too, where the server opens log files differently and some tests only run there; it is not a required check unless an admin adds it.

## Releases

- Pushing a tag `vX.Y.Z` runs `.github/workflows/release.yml`. The workflow builds the package and uploads it to PyPI through trusted publishing, in the GitHub environment `pypi`.
- The tag must match `version` in `pyproject.toml`; the workflow fails otherwise.
- No PyPI API tokens exist, in repository secrets or on anyone's machine. The trusted publisher on pypi.org names the workflow file `release.yml` and the environment `pypi`. Renaming either breaks publishing until the publisher on pypi.org is updated to match.
- PyPI versions are immutable. A bad release is fixed by publishing a new version.
