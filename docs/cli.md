# Chronos CLI

The `chronos` command is a one-off wrapper around `ChronosWorkspaceContext` and
its named store APIs. A workspace can contain one store or several. Each command
opens its configured stores, calls the API, prints the returned data, and closes
connections. Stored data persists; the CLI keeps no background connection or
current-branch state.

## Install

The CLI ships with `chronos-core`. Follow [installation](installation.md) for
native build dependencies. From the repository root, install the workspace package:

```sh
uv sync --package chronos-core
uv run --package chronos-core chronos --help
```

You do not need to activate the virtual environment when using `uv run`.
An installed wheel also provides `chronos`; `python -m chronos_core.cli` invokes
the same application.

On macOS with Homebrew Python, build against the same SQLite library Python uses.
If Python uses Homebrew SQLite, explicitly select it when rebuilding:

```sh
brew install sqlite libpq boost
CMAKE_PREFIX_PATH="$(brew --prefix libpq)" \
uv sync --package chronos-core --reinstall-package chronos-core \
  -C "cmake.define.SQLite3_INCLUDE_DIR=$(brew --prefix sqlite)/include" \
  -C "cmake.define.SQLite3_LIBRARY=$(brew --prefix sqlite)/lib/libsqlite3.dylib"
```

Mixing Python's Homebrew SQLite connection with a native extension linked to
macOS's SQLite can crash the process. After a custom build, use
`uv run --no-sync --package chronos-core chronos ...` to run the installed build
without syncing it again.

## Workspaces

Configure named stores in `chronos.toml`. For example, one SQLite store:

```toml
[stores.app]
kind = "sqlite"
database_url = "sqlite:///.chronos/app.sqlite"
```

Save the example as `chronos.toml` and create `.chronos/` first. Local database URLs and Qdrant paths resolve relative
to the TOML file. Configuration precedence is `--config PATH`, then
`CHRONOS_WORKSPACE_CONFIG`, then `chronos.toml` in the current directory. A
workspace name is not required. Connection strings may reference `${ENV_VAR}`;
unset references are errors. `.env` files are not loaded automatically.

From the repository root, run the commands below. If `chronos` is already on
your PATH, you can use it directly in place of the `uv run` invocation.

```sh
mkdir -p .chronos
uv run --package chronos-core chronos table create --store app \
  'CREATE TABLE items (id INTEGER PRIMARY KEY, value TEXT)'
uv run --package chronos-core chronos table register --store app items --primary-key id
uv run --package chronos-core chronos branch create experiment
uv run --package chronos-core chronos query --store app --branch experiment 'SELECT * FROM items'
```

SQL participants support `sqlite`, `postgresql`, and `duckdb` kinds, with
`database_url` and optional `metadata_url` (required for DuckDB). Qdrant uses
`kind = "qdrant"`, `metadata_url`, and exactly one of `path` or `url`; remote
connections also accept `api_key` and `timeout`. Select vector operations with
`chronos qdrant --store NAME ...`.

Local database URLs use percent-encoded filenames, resolved relative to the
configuration file. For example, `sqlite:///data%23trial.sqlite` names
`data#trial.sqlite`; `%2520` names a literal `%20`. Characters in the config
directory are encoded automatically. DuckDB paths containing `?` are rejected
because the bundled DuckDB version cannot construct their WAL paths correctly.

Branches, checkpoints, diffs, and merges operate across the workspace. With
independent metadata, `merge preview/apply` calls the coordinated API, which
can retain partial changes if a later participant fails. Atomic mode requires
`[workspace].shared_metadata_url` and matching metadata URLs for every store.
Multiple SQL participants sharing metadata require a nonempty `merge_tables`
scope for each store. See the atomic SQL example below. Use
`merge atomic-preview` to inspect the candidate changes and
`merge atomic-apply --operation-id ID` to publish them. Pass the returned
`--preview-token` to reject a changed preview. Ordinary `diff` can fail in
split-data workspaces because the Python API's diff does not use merge scopes.
See the filesystem sections below for OverlayFS and native ChronosFS setup.

### Long-lived branches: repeated merges, reset and rebase

`merge apply` and `merge atomic-apply` accept `--keep-branch`. After the merge,
the source branch continues from the merged target, keeping its name: it then
reads what the target holds, syncing the target back into it applies nothing,
and its next changes merge into the target again without conflicting with the
ones already merged. Without the option a merge behaves as before: the source
keeps its fork point as the merge base.

```sh
chronos branch create agent
chronos execute "UPDATE items SET v = 2 WHERE id = 1" --store app --branch agent
chronos merge apply agent main --keep-branch
chronos execute "UPDATE items SET v = 3 WHERE id = 1" --store app --branch agent
chronos merge apply agent main --keep-branch   # merges cleanly again
```

`chronos branch reset BRANCH CHECKPOINT` moves a branch back to a checkpoint in
place: the branch keeps its name and metadata, the checkpoint stays readable, and
work continues on the branch. An unknown branch or checkpoint exits with status 1.
`branch create-from-checkpoint NAME CHECKPOINT` is unchanged and still creates a
new branch.

`chronos branch rebase NAME [--onto BRANCH]` replays NAME's unmerged work on top
of BRANCH (default `main`): NAME gets BRANCH's new work and later merges of NAME
do not re-conflict on it. A real clash exits with status 1 and leaves NAME unchanged.
The rebase runs against a temporary branch named `_rebase_NAME_<id>` and always
deletes it; if a process dies mid-rebase, `branch list` shows it and
`branch delete` removes it.

#### Resolving conflicts

When the same row changed on both branches, `merge apply`, `merge atomic-apply`
and `branch rebase` refuse by default. `merge preview SOURCE TARGET` (or
`atomic-preview`) lists each conflict with a `conflict_id`, per store. Choose
`"source"` or `"target"` for every conflict in a JSON object keyed by store name
(`"filesystem"` for the filesystem), with `--resolve JSON` or `--resolve-file PATH`
(not both):

```bash
chronos merge preview agent main      # note each conflicts[].conflict_id
chronos merge apply agent main --resolve '{"app": {"3f2a...": "target", "9bd1...": "source"}}'
chronos branch rebase agent --resolve-file resolution.json
```

Every conflict of a store needs a choice: a missing or stale id, an unknown store
name, or any other choice than `source` or `target` exits with status 1 and
changes nothing. A resolution implies `--policy manual_review`. Conflict ids do
not depend on branch names, so ids from `merge preview agent main` also apply to
`branch rebase agent`. `--policy` also takes `source_wins` and `target_wins`
(settle every conflict that way, no resolution needed) and `manual_review`
(requires `--resolve`); the default stays `abort_on_conflict`. `branch rebase`
takes `--policy` as well. The gateway's `merge_apply`, `merge_atomic` and
`rebase_branch` accept the same `resolution` and `policy`.

## Checked terminal demo

After installation, run `bash examples/cli_workspace_demo.sh --help` from the
repository. The default demo uses PostgreSQL plus embedded Qdrant; set
`CHRONOS_DEMO_POSTGRES_URL` to a fresh demo database, then run:

```sh
bash examples/cli_workspace_demo.sh
```

For SQLite plus embedded Qdrant without servers:

```sh
bash examples/cli_workspace_demo.sh --sqlite
```

The script performs every Chronos operation through the CLI and uses Python
only to check its JSON output. It prints each check, verifies single-store
startup, adding Qdrant, branch isolation, checkpoint restoration, search, and
atomic merging, then removes its branches. It leaves the checkpoint and data
in place and prints the config path for further exploration. Local files go
into a fresh `.chronos/workspace-demo.*` directory; PostgreSQL data remains in
the supplied database. No servers are started or stopped by the script.

## Store operations and output

Prepare existing SQL tables with `table register --store NAME TABLE --primary-key KEY`;
repeat `--primary-key` for composite keys. `table create` runs one ordinary CREATE
TABLE statement before registration; it is not a branch-local schema change.
`UNIQUE` in `table create` (on a column or as `UNIQUE (a, b)`) is taken out of
the physical table and declared to Chronos; once the table is registered it is
enforced within each branch. A write that would leave two rows with the same
non-NULL values on one branch fails (exit 1, `UniqueViolationError`), and a
merge that would do so in the target is listed as a conflict and refused. NULLs
never conflict, and the same value on two branches is fine. For a table created
without it, pass `--unique COL[,COL...]` (repeatable) to `table register`;
existing rows on every branch are checked first. Each constraint gets a
Chronos index named `table_col_key`.

After registration, use the branch-session `query` and `execute` commands for
managed reads and writes. See [integration](integration.md) before adopting
application data; direct access to the original table bypasses Chronos.

`table info --store NAME TABLE` calls `describe_table()` and prints whether the
table exists, whether it is registered, its primary key, and its columns as
`name`/`type` pairs, and its Chronos indexes. Registered tables are described from Chronos's table
registry, reread on every call, so the answer is current right after
registration, including registration by another process. A table that exists
but is not registered is described from the database, with `primary_key` set to
`null`; a missing table reports `exists: false` and exits 0. Schema is not
branched, so the answer is the same on every branch and the command takes no
`--branch`.

```sh
chronos table info --store app items
```

```json
{"table": "items", "exists": true, "registered": true, "primary_key": ["id"],
 "columns": [{"name": "id", "type": "INTEGER"}, {"name": "value", "type": "TEXT"}],
 "indexes": [{"name": "items_value", "table": "items", "columns": ["value"], "backend": "interval"}]}
```

`table index --store NAME TABLE --column COL` calls `create_index()` on a
registered table and prints the index; repeat `--column` for a multi-column
index and pass `--name` to choose its name. Chronos maintains the index on
every branch. Partial (`WHERE`) and unique indexes are not supported; declare
uniqueness with `UNIQUE` in `table create` or `table register --unique`.

```sh
chronos table index --store app items --column value --name items_value
```

SQL accepts text, `--file PATH`, or `--stdin`. Piped input is read automatically
when no source is supplied. Sources are mutually exclusive; SQL is passed to the
API without splitting scripts. `--params` accepts a JSON object of named values.
Branch defaults are `main`.

```sh
chronos execute --store app --branch experiment \
  'INSERT INTO items (id, value) VALUES (:id, :value)' \
  --params '{"id": 1, "value": "candidate"}'
chronos query --store app --file query.sql
printf 'SELECT * FROM items' | chronos query --store app
```

`upsert --store NAME TABLE ROWS` calls the branch session's `upsert_rows()`: rows
are a JSON array of objects, inserted or replaced by the table's registered
primary key. SQL `INSERT ... ON CONFLICT (primary key columns) DO UPDATE SET ...`
also works through `execute`, with PostgreSQL's meaning: `EXCLUDED.col` is the
proposed value, a plain or table-qualified column is the current value, and
columns the statement does not assign are kept. The conflict target must be the
table's primary key; a `WHERE` on the update is not supported.
`transaction --store NAME OPERATIONS` runs several writes on one branch inside the
session's `transaction()`, so they commit or roll back together. Operations are
a JSON array; each one is keyed by the command it stands for:
`{"execute": SQL, "params": {...}}` or `{"upsert": TABLE, "rows": [...]}`. The
result is the list of the API's per-operation results. Both commands accept
JSON text, `--file`, or `--stdin`, like the Qdrant point commands.

```sh
chronos upsert items '[{"id": 1, "value": "updated"}]' --store app --branch experiment
chronos transaction --store app --branch experiment '[
  {"upsert": "objects", "rows": [{"key": "a", "body": "..."}]},
  {"execute": "INSERT INTO catalog (key) VALUES (:key)", "params": {"key": "a"}}
]'
```

`branch create` and `checkpoint create` accept `--metadata` with a JSON object,
passed to the workspace API. Branch and checkpoint records with metadata are
read from one named SQL store, because the workspace API lists only branch
names: `branch list --store NAME` prints that store's branch records,
`branch update-metadata BRANCH METADATA --store NAME` replaces a branch's
metadata, and `checkpoint list --store NAME` prints checkpoint records,
optionally narrowed by `--branch` and `--metadata-filter` (a JSON object of
values to match). Without shared metadata, `update-metadata` changes only the
named store's record.

Qdrant requires `chronos-core[qdrant]`. Register collections, then use point and
search commands on a selected store. Dense vectors and payloads are JSON; point
upserts and searches also accept `--file` and `--stdin`.

```sh
chronos qdrant --store vectors collection register documents --dimensions 3
chronos qdrant --store vectors point upsert documents one \
  '{"vector": [1, 0, 0], "payload": {"title": "Example"}}' --branch experiment
chronos qdrant --store vectors search documents '[1, 0, 0]' --branch experiment
```

Except for `fs run`'s default command-output mode described below, results are
the API's JSON values, including workspace store names and result
field names. `None` prints nothing. Dataclasses become objects, dates use ISO
strings, decimals become strings, and bytes become tagged base64 objects.
Expected operational errors go to stderr with exit code 1; invalid CLI arguments
use exit code 2. Help opens no connections. JSON output can be piped to `jq` or
redirected to a file.
Non-finite floats returned by the API fail clearly because JSON cannot represent
them; query execution and the API's returned values are not modified.

Bytes use one tagged form in both directions: `{"encoding": "base64", "data":
"<base64>"}`. Results print bytes this way, and the same object is accepted as a
value in `--params`, in `upsert` rows, and in `transaction` operations, where it
is decoded to bytes before calling the API. A query result can therefore be
written back unchanged. Only an object with exactly those two keys and
`"encoding": "base64"` is decoded, and only as a top-level value of a parameter
object or row; any other object stays JSON. Invalid base64 is a usage error
(exit code 2).

```sh
chronos upsert files '[{"id": 1, "data": {"encoding": "base64", "data": "AP8KYQ=="}}]' --store app
chronos query --store app 'SELECT data FROM files WHERE id = :id' --params '{"id": 1}'
```

## Persistent mode

Each ordinary invocation opens and closes the workspace. For many small calls,
`chronos --persistent` opens the workspace once and then reads one command per
stdin line, written exactly as its arguments would follow `chronos` (split with
shell quoting rules). It writes one JSON line per command and exits when stdin
closes, closing the workspace:

```sh
printf '%s\n' \
  'branch create agent' \
  'query --store app --branch agent "SELECT * FROM items"' |
  chronos --config chronos.toml --persistent
```

```json
{"ok": true, "exit_code": 0, "result": null, "output": null, "error": null}
{"ok": true, "exit_code": 0, "result": [{"id": 1, "value": "base"}], "output": null, "error": null}
```

`result` is the JSON the one-shot command prints (or `null` when it prints
nothing), and `exit_code` is its exit status. Errors that would go to stderr are
in `error`; the process keeps serving after a failed command. Commands whose
output is not JSON, such as `--help`, `fs read`, or `fs run` without `--json`,
return it in `output` as text (or tagged base64 for non-UTF-8 bytes).

The workspace is chosen at startup with `--config` or `CHRONOS_WORKSPACE_CONFIG`;
command lines cannot change it. Stdin carries the command stream, so commands
inside persistent mode take SQL and JSON as text or `--file`, not `--stdin`.
`fs mount` is rejected because it runs in the foreground. Each command still
checks out its branch and closes its sessions, so results match one-shot
commands. Startup failures print to stderr and exit 1 before any command is read.

### Open transactions

Commands autocommit by default. In persistent mode, `begin --store NAME
[--branch BRANCH]` enters that branch session's `transaction()` and keeps it
open across lines; `commit` leaves it normally and `rollback` leaves it with an
error, so the API commits or rolls back. Until then, `query`, `execute`, and
`upsert` on the same store and branch run inside the transaction and see its
earlier writes:

```sh
printf '%s\n' \
  'table info skill --store app' \
  'begin --store app --branch agent' \
  'query --store app --branch agent "SELECT count(*) AS n FROM skill WHERE key = '\''a'\''"' \
  'upsert skill '\''[{"key": "a", "body": "..."}]'\'' --store app --branch agent' \
  'commit' |
  chronos --persistent
```

Prepare tables (`table create`, `table register`, `table index`) before
`begin`: they are refused inside a transaction, because they commit on their
own and, with SQLite, need the write lock the transaction holds. `table info`
only reads and is allowed inside a transaction.

- While a transaction is open, every other command is refused with exit code 1,
  including `query`/`execute`/`upsert` on another store or branch, `begin`,
  `transaction`, and branch, checkpoint, merge, and table commands other than
  `table info`. A refused
  command does not affect the transaction.
- If a command inside the transaction fails, only `rollback` is accepted;
  everything else, including `commit`, is refused until then.
- `commit` or `rollback` with no open transaction exits 1.
- When stdin closes with a transaction open, it is rolled back.
- `begin`, `commit`, and `rollback` exist only in persistent mode; one-shot
  invocations exit 2. Use `transaction` to group statements in one call.

With SQLite, a transaction holds the database's write lock from its first write
until commit or rollback. Other processes using that database, including
one-shot `chronos` commands, fail with `database is locked` during that time.
Keep transactions short. PostgreSQL does not lock other readers out; they see
the data as of the last commit.

## OverlayFS workspace

The OverlayFS participant wraps `ChronosFilesystemStore` and requires Linux,
`fuse-overlayfs`, `fusermount3` (or `fusermount`), and permission to use `/dev/fuse`.
It can be the only participant or accompany named SQL/Qdrant stores. Configure
an existing base directory and an explicit persistent state directory, preferably
outside the base directory. Relative paths resolve against the TOML file:

```toml
[filesystem]
root = "base"
state_dir = ".chronos/filesystem"
```

Branch, checkpoint, and diff commands include this participant automatically.
Run ordinary programs against a branch using the existing session `run()` API:

```sh
chronos branch create experiment
chronos fs run --branch experiment -- sh -c 'printf "hello\n" > report.txt'
chronos fs run --branch experiment -- cat report.txt
chronos checkpoint create saved --branch experiment
chronos diff main experiment
chronos merge preview experiment main --policy api-default
chronos merge apply experiment main --policy api-default
```

`fs run` defaults to branch `main` and working directory `.`. Options must precede
`-- COMMAND...`. `--cwd` selects a directory within the branch; `--timeout` passes
a timeout in seconds; `--env '{"NAME":"value"}'` replaces the child environment
(the API inherits the current environment when this option is omitted). Commands
are passed as argument lists; shell syntax requires explicitly running a shell.
The mounted working directory is not a security sandbox for the child process.

Output is captured by the API and printed to stdout/stderr after completion.
The CLI exits with the child's exit code (signals use the shell convention
`128 + signal`). `--json` instead prints the API result fields `args`, `returncode`,
`stdout`, and `stderr`, while retaining that exit status. These child-generated
outputs are passed through as-is. Startup failures and timeouts exit with code 1.

`--policy api-default` passes `None` to the workspace API. This is required for
the current filesystem merge implementation, which applies file-level changes
without three-way conflict detection. The existing `abort_on_conflict` default
and explicit policies remain unchanged; the API rejects them for this filesystem.
The CLI's OverlayFS backend does not support shared-metadata atomic workspaces.
These configurations are rejected before opening stores. Coordinated merges do not promise all-store rollback.

Each invocation releases its mounts while preserving state and versioned files.
Use short-lived commands; this interface does not keep a mount alive for later
external use or background processes. For a disposable demo, keep the base,
configuration, and state inside one dedicated directory, and remove that directory
only after commands finish and its mounts are released.

Filesystem integration tests live in `TestWorkspaceFilesystemWorkflows` in
`tests/test_cli_integration.py`. Run them in Linux with the dependencies above:

```sh
CHRONOS_CLI_REQUIRE_FILESYSTEM=ON python -m pytest \
  tests/test_cli_integration.py::TestWorkspaceFilesystemWorkflows -q
```

For Docker, the test container needs `/dev/fuse`, `SYS_ADMIN`, and a mount-permitting
security profile (for example `--device /dev/fuse --cap-add SYS_ADMIN
--security-opt apparmor=unconfined`). Keep test data on the container's Linux
filesystem. The required-test flag prevents missing dependencies from counting
as a successful skipped run.

## Native ChronosFS workspace

Native ChronosFS stores versioned files in Chronos. Use a Linux package built
with `CHRONOS_WITH_FILESYSTEM=ON`. File commands use the Python API directly
and do not need a FUSE mount. Select one filesystem backend per workspace.
Omitting `kind` keeps the existing OverlayFS configuration behavior.

```toml
[filesystem]
kind = "chronosfs"
database_url = "sqlite:///files.sqlite"
```

```sh
chronos branch create experiment
printf 'hello\n' | chronos fs write /notes/report.txt --branch experiment --parents --stdin
chronos fs ls /notes --branch experiment
chronos fs read /notes/report.txt --branch experiment
```

`fs read` writes raw bytes to stdout. `fs write` accepts either `--file PATH`
or `--stdin` and prints the API's result as JSON. `fs run` is available with
the OverlayFS backend.

For an atomic workspace with SQLite, configure the SQL store and native
ChronosFS to use the same database:

```toml
[workspace]
shared_metadata_url = "sqlite:///app.sqlite"

[stores.app]
kind = "sqlite"
database_url = "sqlite:///app.sqlite"

[filesystem]
kind = "chronosfs"
database_url = "sqlite:///app.sqlite"
```

Use the existing `merge atomic-preview` and `merge atomic-apply` commands to
publish SQL and filesystem changes together. The API preview can show the
filesystem changes both as interval rows under the SQL participant and as
file changes under the filesystem participant.

To keep SQL rows and native file data in separate databases, put the SQL
participant's table scope in the workspace TOML:

```toml
[workspace]
shared_metadata_url = "sqlite:///app.sqlite"

[stores.app]
kind = "sqlite"
database_url = "sqlite:///app.sqlite"
merge_tables = ["items"]

[filesystem]
kind = "chronosfs"
database_url = "sqlite:///files.sqlite"
metadata_url = "sqlite:///app.sqlite"
```

Omitting `merge_tables` or setting it to `[]` keeps the API's all-tables
default. Split atomic configurations that require explicit table ownership
need a nonempty list. The CLI passes that list to `set_merge_table_scope()`
when it opens the SQL store. Register tables separately with `chronos table register`.
Update the scope when you want another registered table included in merges.
This setting controls merge scope and does not change workspace `diff`.

On Linux with FUSE access, you can also mount a native branch into an existing
directory:

```sh
mkdir -p ./chronos-mount
chronos fs mount ./chronos-mount --branch experiment
```

The command stays in the foreground. Use the directory from another terminal
and unmount it there with `fusermount3 -u ./chronos-mount` when finished.
Repeat `--option` (or `-o`) to pass individual FUSE options to the Python API.

## Atomic merge across SQL stores

Declare each SQL store in the workspace TOML and point each one at the shared
metadata database. Give each store an explicit `merge_tables` list containing
the tables it should handle during an atomic merge:

```toml
[workspace]
shared_metadata_url = "sqlite:///metadata.sqlite"

[stores.app]
kind = "sqlite"
database_url = "sqlite:///app.sqlite"
metadata_url = "sqlite:///metadata.sqlite"
merge_tables = ["items"]

[stores.audit]
kind = "sqlite"
database_url = "sqlite:///audit.sqlite"
metadata_url = "sqlite:///metadata.sqlite"
merge_tables = ["events"]
```

Register each table in its owning store. Use `merge atomic-preview` to inspect
the changes per store and `merge atomic-apply` to publish them together.
`merge_tables` is forwarded to the Python API's merge scope. To compare a
candidate for publication in this split setup, use atomic preview. The
ordinary workspace `diff` API does not use merge scopes and can fail when it
looks for a table owned by a different data database.
