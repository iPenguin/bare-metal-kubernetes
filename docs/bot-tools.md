# Bot tools

`bot-tools.yaml` installs CLI tools and Python libraries for bots into
`~/.local/bin`, without sudo. Binaries are checked against pinned sha256
values; Python packages go in a venv at `~/.local/share/bot-tools/venv`,
installed from the hash-locked `roles/bot_tools/files/requirements.lock`
(wheels only). Binary versions are pinned in `hosts/group_vars/all/versions.yaml`
(`bot_tools_*`); Python pins live in `roles/bot_tools/files/requirements.in`.
After bumping a Python pin, regenerate the lock:

```sh
uv pip compile --universal --python-version 3.11 --generate-hashes \
  -o roles/bot_tools/files/requirements.lock roles/bot_tools/files/requirements.in
```

Then refresh `images/agent-box/bot-tools.lock` from the same hashes.
CI (`scripts/check-bot-tools-lock.py`) fails if that file is not a hash-locked subset of the playbook lock.

The playbook overwrites any existing files or symlinks with the same names in `~/.local/bin`.

Linux x86_64 only; needs `python3` >= 3.11 with the `venv` module.

## Run

```sh
# this machine
ansible-playbook -i localhost, -c local bot-tools.yaml
# a remote host in the inventory
ansible-playbook -i hosts/hosts.yaml bot-tools.yaml -e bot_tools_hosts=<host>
# another home directory (for example a test prefix)
ansible-playbook -i localhost, -c local bot-tools.yaml -e bot_tools_home=/path
```

Add `~/.local/bin` to `PATH`. Use `bot-python` for the Python libraries.

The `agent-box` image bakes the same binary pins plus a venv with `httpx[cli]`,
`tenacity`, `jsonschema`, `pydantic` and `duckdb` (`images/agent-box`). It skips
`trafilatura`, `feedparser` and `PyMuPDF`. Those tools come from the image
(`/usr/local/bin`, `/opt/bot-tools/venv`); hashes live in
`images/agent-box/bot-tools.lock`, a subset of the playbook lock checked in CI.

## Tools

| Tool | What it is | Bot use |
| --- | --- | --- |
| `yq` | YAML/JSON/TOML processor | Read and edit manifests, Helm values and playbook vars |
| `tea` | Gitea CLI | List, open and comment on Gitea issues and PRs |
| `fd` | Fast file finder | Find files by name in a repo |
| `duckdb` | SQL engine, CLI and Python library | Query CSV, JSON, Parquet and logs with SQL |
| `sqlite3` | SQLite shell (prebuilt, no sudo) | Inspect and query SQLite databases |
| `trafilatura` | Web article text extraction, CLI and library | Pull readable text from web pages |
| `feedparser` | RSS/Atom parser library | Read feeds for new items |
| `tenacity` | Retry library | Retry flaky HTTP or API calls with backoff |
| `httpx` | HTTP client, CLI and library | Fetch URLs and call APIs, HTTP/2 and async |
| `jsonschema` | JSON Schema validator, CLI and library | Validate JSON/YAML data and tool output against a schema |
| `pydantic` | Data validation library | Parse and validate config and structured data |
| `pymupdf` | PDF library and CLI (PyMuPDF) | Extract text, tables and layout from PDFs |
