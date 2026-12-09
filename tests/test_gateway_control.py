"""The gateway's Python control entry point, against SQLite stores without the gateway."""
from __future__ import annotations

import json
from functools import partial
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from chronos_core.control import gateway as gateway_module
from chronos_core.control.gateway import GatewayControl
from chronos_core.branching import MergeResolution, UniqueViolationError


def _control(tmp_path: Path, **store: Any) -> GatewayControl:
    database = tmp_path / "app.sqlite"
    with sqlite3.connect(database) as connection:
        connection.execute("CREATE TABLE orders (id INTEGER PRIMARY KEY, state TEXT)")
    entry = {"data_url": f"sqlite:///{database}", **store}
    return GatewayControl(json.dumps({"workspaces": {"local": {"stores": {"app": entry}}}}))


def _call(control: GatewayControl, operation: str, workspace: str = "local", **args: Any) -> tuple[int, Any]:
    response = json.loads(control.handle(json.dumps(
        {"operation": operation, "workspace": workspace, "args": args})))
    return response["status"], response["body"]


@pytest.fixture
def control(tmp_path: Path):
    control = _control(tmp_path)
    yield control
    control.close()


def _with_feature_branch(control: GatewayControl) -> None:
    assert _call(control, "register_table", store="app", table="orders", primary_key=["id"])[0] == 201
    workspace = control._open(control._workspaces["local"])
    workspace.stores["app"].checkout("main").execute("INSERT INTO orders (id, state) VALUES (1, 'new')")
    workspace.create_branch("feature")
    workspace.stores["app"].checkout("feature").execute("UPDATE orders SET state = 'paid' WHERE id = 1")


def test_branches_checkpoints_and_diff(control: GatewayControl) -> None:
    _with_feature_branch(control)
    assert _call(control, "list_branches") == (200, ["feature", "main"])
    status, records = _call(control, "list_branches", store="app")
    assert status == 200 and {record["branch_id"] for record in records} == {"feature", "main"}

    status, record = _call(control, "update_branch_metadata", store="app", branch="feature",
                           metadata={"agent": "a1"})
    assert status == 200 and record["metadata"] == {"agent": "a1"}

    status, created = _call(control, "create_checkpoint", name="cp1", branch="feature", metadata={"run": 1})
    assert status == 201 and created["app"]["checkpoint_id"] == "cp1"
    # Query parameters carry the metadata filter as JSON text.
    status, listed = _call(control, "list_checkpoints", store="app", metadata_filter='{"run": 1}')
    assert status == 200 and [item["checkpoint_id"] for item in listed] == ["cp1"]
    assert _call(control, "list_checkpoints", store="app", metadata_filter={"run": 2}) == (200, [])

    status, diff = _call(control, "diff", left="main", right="feature")
    assert status == 200
    assert diff["app"]["changes"][0]["after"] == {"id": 1, "state": "paid"}


def test_reset_branch_moves_a_branch_back_to_a_checkpoint(control: GatewayControl) -> None:
    _with_feature_branch(control)
    workspace = control._open(control._workspaces["local"])
    app = workspace.stores["app"]
    assert _call(control, "update_branch_metadata", store="app", branch="feature", metadata={"agent": "a1"})[0] == 200
    assert _call(control, "create_checkpoint", name="paid", branch="feature")[0] == 201
    app.checkout("feature").execute("UPDATE orders SET state = 'lost' WHERE id = 1")

    assert _call(control, "reset_branch", branch="feature", checkpoint="paid") == (200, None)
    assert app.checkout("feature").query("SELECT state FROM orders") == [{"state": "paid"}]
    # Same branch and metadata, no new branch, and the checkpoint stays readable.
    assert _call(control, "list_branches") == (200, ["feature", "main"])
    records = {record["branch_id"]: record for record in _call(control, "list_branches", store="app")[1]}
    assert records["feature"]["metadata"] == {"agent": "a1"}
    assert app.checkout_checkpoint("paid").query("SELECT state FROM orders") == [{"state": "paid"}]

    assert _call(control, "reset_branch", branch="feature", checkpoint="missing")[0] == 404
    assert _call(control, "reset_branch", branch="ghost", checkpoint="paid")[0] == 404
    assert _call(control, "reset_branch", branch="feature") == (400, {"error": "checkpoint is required"})


def test_rebase_branch_passes_arguments_to_the_operation(control: GatewayControl, monkeypatch) -> None:
    calls: list[tuple[Any, ...]] = []

    def record(workspace: Any, *args: Any, **kwargs: Any) -> Any:
        calls.append((*args, kwargs))
        return {"app": {"applied": 1}}

    monkeypatch.setattr(gateway_module.operations, "rebase_branch", record)
    assert _call(control, "rebase_branch", branch="feature") == (200, {"app": {"applied": 1}})
    assert _call(control, "rebase_branch", branch="feature", onto="dev")[0] == 200
    # A resolution (an object, or JSON text from a query parameter) defaults the policy to manual_review.
    choices = {"app": {"abc": "source"}}
    assert _call(control, "rebase_branch", branch="feature", resolution=choices)[0] == 200
    assert _call(control, "rebase_branch", branch="feature", resolution=json.dumps(choices),
                 policy="target_wins")[0] == 200
    assert _call(control, "rebase_branch", branch="feature", policy="source_wins")[0] == 200
    resolution = {"app": MergeResolution({"abc": "source"})}
    assert calls == [
        ("feature", "main", {"resolution": None, "policy": None}),
        ("feature", "dev", {"resolution": None, "policy": None}),
        ("feature", "main", {"resolution": resolution, "policy": "manual_review"}),
        ("feature", "main", {"resolution": resolution, "policy": "target_wins"}),
        ("feature", "main", {"resolution": None, "policy": "source_wins"}),
    ]
    for bad in ('[1]', '{"nowhere": {}}', {"app": {"abc": 1}}, {"app": ["abc"]}, "{"):
        status, _ = _call(control, "rebase_branch", branch="feature", resolution=bad)
        assert status == 400, bad
    assert len(calls) == 5
    assert _call(control, "rebase_branch") == (400, {"error": "branch is required"})
    assert _call(control, "rebase_branch", branch="feature", extra=1) == (
        400, {"error": "unexpected arguments: extra"})


def test_rebase_branch_pulls_main_into_a_long_lived_branch(tmp_path: Path) -> None:
    # Merges need shared table structure (the native engine has no schema-branching merge).
    control = _shared_control(tmp_path)
    try:
        call = partial(_call, control, workspace="shared")
        assert call("apply_ddl", store="app", sql="CREATE TABLE orders (id INTEGER PRIMARY KEY, state TEXT)")[0] == 200
        workspace = control._open(control._workspaces["shared"])
        app = workspace.stores["app"]
        app.checkout("main").execute("INSERT INTO orders (id, state) VALUES (1, 'new'), (2, 'new'), (3, 'new')")
        workspace.create_branch("agent")
        workspace.create_branch("other")
        states = lambda branch: {r["id"]: r["state"] for r in app.checkout(branch).query(  # noqa: E731
            "SELECT id, state FROM orders")}
        set_state = lambda branch, key, value: app.checkout(branch).execute(  # noqa: E731
            "UPDATE orders SET state = :state WHERE id = :id", {"state": value, "id": key})

        set_state("agent", 1, "agent")  # unmerged work
        set_state("other", 2, "other")
        assert call("merge_atomic", source="other", target="main", operation_id="o1")[1]["status"] == "committed"

        status, _ = call("rebase_branch", branch="agent")
        assert status == 200
        assert states("agent") == {1: "agent", 2: "other", 3: "new"}
        # Editing the pulled row merges back without a conflict.
        set_state("agent", 2, "agent")
        status, result = call("merge_atomic", source="agent", target="main", operation_id="a1")
        assert status == 200 and (result["status"], result["selected"]) == ("committed", 2), result

        # A real clash is refused and leaves the branch as it was.
        set_state("agent", 3, "agent")
        set_state("main", 3, "main")
        status, body = call("rebase_branch", branch="agent")
        assert status == 400 and "conflict" in body["error"], body
        assert states("agent")[3] == "agent"
        assert sorted(call("list_branches")[1]) == ["agent", "main", "other"]
    finally:
        control.close()


def test_merge_and_rebase_take_a_resolution_or_policy(tmp_path: Path) -> None:
    control = _shared_control(tmp_path)
    try:
        call = partial(_call, control, workspace="shared")
        assert call("apply_ddl", store="app", sql="CREATE TABLE orders (id INTEGER PRIMARY KEY, state TEXT)")[0] == 200
        workspace = control._open(control._workspaces["shared"])
        app = workspace.stores["app"]
        app.checkout("main").execute("INSERT INTO orders (id, state) VALUES (1, 'new'), (2, 'new')")
        states = lambda branch: {r["id"]: r["state"] for r in app.checkout(branch).query(  # noqa: E731
            "SELECT id, state FROM orders")}

        def diverge(name: str, branch_state: str, main_state: str) -> dict[int, str]:
            """Both the branch and main change rows 1 and 2; returns the conflict ids by row."""
            workspace.create_branch(name)
            for key in (1, 2):
                app.checkout(name).execute("UPDATE orders SET state = :s WHERE id = :id", {"s": branch_state, "id": key})
                app.checkout("main").execute("UPDATE orders SET state = :s WHERE id = :id", {"s": main_state, "id": key})
            preview = call("merge_atomic_preview", source=name, target="main")[1]["stores"]["app"]
            return {c["key"]["id"]: c["conflict_id"] for c in preview["conflicts"]}

        ids = diverge("agent", "agent", "main")
        assert set(ids) == {1, 2}
        merge = partial(call, "merge_atomic", source="agent", target="main")
        # Missing, stale, unknown-store and malformed resolutions refuse and change nothing.
        for n, bad in enumerate([{"app": {ids[1]: "target"}}, {"app": {**{i: "source" for i in ids.values()}, "x": "source"}},
                                 {"nowhere": {}}, {"app": {ids[1]: "target", ids[2]: 5}}]):
            status, body = merge(operation_id=f"bad-{n}", resolution=bad)
            assert status == 400, (bad, body)
        assert merge(operation_id="bad-default")[0] == 400
        assert states("main") == {1: "main", 2: "main"}
        status, result = merge(operation_id="ok", resolution={"app": {ids[1]: "target", ids[2]: "source"}})
        assert status == 200 and result["status"] == "committed", result
        assert states("main") == {1: "main", 2: "agent"}

        # Rebase takes the same choices (JSON text, as query parameters carry it), then merges cleanly.
        ids = diverge("worker", "worker", "main2")
        assert call("rebase_branch", branch="worker")[0] == 400
        assert call("rebase_branch", branch="worker", resolution={"app": {ids[1]: "target"}})[0] == 400
        assert states("worker") == {1: "worker", 2: "worker"}
        resolution = json.dumps({"app": {ids[1]: "target", ids[2]: "source"}})
        assert call("rebase_branch", branch="worker", resolution=resolution)[0] == 200
        assert states("worker") == {1: "main2", 2: "worker"}
        assert call("merge_atomic", source="worker", target="main", operation_id="w1")[1]["status"] == "committed"
        assert states("main") == {1: "main2", 2: "worker"}

        diverge("target-worker", "t-branch", "t-main")
        assert call("rebase_branch", branch="target-worker", policy="target_wins")[0] == 200
        assert states("target-worker") == {1: "t-main", 2: "t-main"}
        diverge("source-worker", "s-branch", "s-main")
        assert call("rebase_branch", branch="source-worker", policy="source_wins")[0] == 200
        assert states("source-worker") == {1: "s-branch", 2: "s-branch"}
        assert call("merge_atomic", source="source-worker", target="main", operation_id="s1",
                    policy="target_wins")[1]["status"] == "committed"
    finally:
        control.close()


def test_tables_and_indexes(control: GatewayControl) -> None:
    assert _call(control, "register_table", store="app", table="orders", primary_key="id") == (201, None)
    status, index = _call(control, "create_index", store="app", table="orders", columns=["state"])
    assert status == 201 and index["columns"] == ["state"]
    status, body = _call(control, "create_index", store="app", table="missing", columns=["state"])
    assert status == 404
    # describe_table refuses under branch-local schema, as in the CLI with schema branching.
    status, body = _call(control, "table_info", store="app", table="orders")
    assert status == 400 and "branch-local schemas" in body["error"]


def test_register_table_declares_unique(control: GatewayControl) -> None:
    status, _ = _call(control, "register_table", store="app", table="skill", primary_key=["id"],
                      create_sql="CREATE TABLE skill (id TEXT PRIMARY KEY, slug TEXT UNIQUE, org TEXT, name TEXT)",
                      unique=[["org", "name"]])
    assert status == 201
    app = control._open(control._workspaces["local"]).stores["app"]
    assert sorted(c.columns for c in app.list_unique_constraints("skill")) == [("org", "name"), ("slug",)]
    main = app.checkout("main")
    main.execute("INSERT INTO skill (id, slug, org, name) VALUES ('1', 'web-search', 'a', 'x')")
    for duplicate in ("('2', 'web-search', 'b', 'y')", "('3', 'other', 'a', 'x')"):
        with pytest.raises(UniqueViolationError):
            main.execute(f"INSERT INTO skill (id, slug, org, name) VALUES {duplicate}")
    assert _call(control, "register_table", store="app", table="skill", primary_key=["id"],
                 unique=["slug"])[0] == 400

    # Declaring UNIQUE over rows that already repeat is refused with 23505.
    _call(control, "register_table", store="app", table="orders", primary_key=["id"])
    orders = app.checkout("main")
    orders.execute("INSERT INTO orders (id, state) VALUES (1, 'new'), (2, 'new')")
    status, body = _call(control, "register_table", store="app", table="orders", primary_key=["id"],
                         unique=[["state"]])
    assert status == 400 and body["sqlstate"] == "23505" and "duplicated on branch main" in body["error"], body


def test_request_errors(control: GatewayControl) -> None:
    assert _call(control, "list_branches", workspace="other")[0] == 404
    assert _call(control, "list_branches", store="missing") == (404, {"error": "unknown store 'missing'"})
    assert _call(control, "drop_everything") == (400, {"error": "unknown operation"})
    assert _call(control, "diff", left="main") == (400, {"error": "right is required"})
    assert _call(control, "diff", left="main", right="feature", extra="1") == (
        400, {"error": "unexpected arguments: extra"})
    assert _call(control, "update_branch_metadata", store="app", branch="main", metadata="[1]")[0] == 400
    assert _call(control, "merge_preview", source="a", target="main", policy="any")[0] == 400
    _call(control, "register_table", store="app", table="orders", primary_key=["id"])
    assert _call(control, "diff", left="main", right="ghost")[0] == 404
    assert _call(control, "update_branch_metadata", store="app", branch="ghost", metadata={})[0] == 404
    assert json.loads(control.handle("[]"))["status"] == 400


def test_merges_call_operations_with_cli_defaults(control: GatewayControl, monkeypatch) -> None:
    calls: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []

    def recorder(name: str):
        def record(workspace: Any, *args: Any, **kwargs: Any) -> Any:
            calls.append((name, args, kwargs))
            return {"operation": name}
        return record

    for name in ("merge_preview", "merge_apply", "merge_atomic_preview", "merge_atomic"):
        monkeypatch.setattr(gateway_module.operations, name, recorder(name))

    assert _call(control, "merge_preview", source="feature", target="main") == (200, {"operation": "merge_preview"})
    _call(control, "merge_apply", source="feature", target="main", policy="api-default")
    _call(control, "merge_atomic_preview", source="feature", target="main", policy="snapshot_isolation")
    _call(control, "merge_atomic", source="feature", target="main", operation_id="op-1", preview_token="t")
    assert _call(control, "merge_atomic", source="feature", target="main")[0] == 400
    assert calls == [
        ("merge_preview", ("feature", "main", "abort_on_conflict"), {}),
        ("merge_apply", ("feature", "main", None), {"resolution": None}),
        ("merge_atomic_preview", ("feature", "main", "snapshot_isolation"), {}),
        ("merge_atomic", ("feature", "main"),
         {"operation_id": "op-1", "preview_token": "t", "policy": "abort_on_conflict", "resolution": None}),
    ]
    # A resolution defaults the policy to manual_review; the new policies are accepted.
    calls.clear()
    choices = {"app": {"abc": "target"}}
    _call(control, "merge_apply", source="feature", target="main", resolution=choices)
    _call(control, "merge_atomic", source="feature", target="main", operation_id="op-2",
          resolution=json.dumps(choices), policy="source_wins")
    for policy in ("source_wins", "target_wins", "manual_review"):
        _call(control, "merge_atomic_preview", source="feature", target="main", policy=policy)
    assert _call(control, "merge_preview", source="feature", target="main", resolution=choices) == (
        400, {"error": "unexpected arguments: resolution"})
    resolution = {"app": MergeResolution({"abc": "target"})}
    assert calls == [
        ("merge_apply", ("feature", "main", "manual_review"), {"resolution": resolution}),
        ("merge_atomic", ("feature", "main"), {"operation_id": "op-2", "preview_token": None,
                                               "policy": "source_wins", "resolution": resolution}),
        ("merge_atomic_preview", ("feature", "main", "source_wins"), {}),
        ("merge_atomic_preview", ("feature", "main", "target_wins"), {}),
        ("merge_atomic_preview", ("feature", "main", "manual_review"), {}),
    ]


def test_keep_branch_is_passed_only_when_requested(control: GatewayControl, monkeypatch) -> None:
    calls: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []

    def recorder(name: str):
        def record(workspace: Any, *args: Any, **kwargs: Any) -> Any:
            calls.append((name, args, kwargs))
            return {}
        return record

    for name in ("merge_apply", "merge_atomic"):
        monkeypatch.setattr(gateway_module.operations, name, recorder(name))

    _call(control, "merge_apply", source="agent", target="main", keep_branch=True)
    _call(control, "merge_apply", source="agent", target="main", keep_branch=False)
    # Query parameters carry the flag as text.
    _call(control, "merge_apply", source="agent", target="main", keep_branch="true")
    _call(control, "merge_atomic", source="agent", target="main", operation_id="op-1", keep_branch=True)
    assert _call(control, "merge_apply", source="agent", target="main", keep_branch="yes") == (
        400, {"error": "keep_branch must be true or false"})
    assert _call(control, "merge_preview", source="agent", target="main", keep_branch=True) == (
        400, {"error": "unexpected arguments: keep_branch"})
    assert calls == [
        ("merge_apply", ("agent", "main", "abort_on_conflict"), {"resolution": None, "keep_branch": True}),
        ("merge_apply", ("agent", "main", "abort_on_conflict"), {"resolution": None}),
        ("merge_apply", ("agent", "main", "abort_on_conflict"), {"resolution": None, "keep_branch": True}),
        ("merge_atomic", ("agent", "main"),
         {"operation_id": "op-1", "preview_token": None, "policy": "abort_on_conflict", "resolution": None,
          "keep_branch": True}),
    ]


def test_errors_are_redacted_and_internal_failures_are_500(tmp_path: Path, monkeypatch, capsys) -> None:
    secret = "postgresql://user:hunter2@db.internal/chronos_metadata"
    control = _control(tmp_path, metadata_url=f"sqlite:///{tmp_path / 'metadata.sqlite'}")
    control._workspaces["local"].urls += (secret,)

    def fail(*args: Any) -> Any:
        raise RuntimeError(f"cannot reach {secret}")

    def crash(*args: Any) -> Any:
        raise OSError("hunter2 disk failure")

    monkeypatch.setattr(gateway_module.operations, "diff", fail)
    monkeypatch.setattr(gateway_module.operations, "list_branches", crash)
    monkeypatch.setattr(GatewayControl, "_open", staticmethod(lambda entry, slot=None: None))
    status, body = _call(control, "diff", left="main", right="feature")
    assert status == 400 and body == {"error": "cannot reach <database>"}
    status, body = _call(control, "list_branches")
    assert status == 500 and "hunter2" not in body["error"]
    assert "hunter2" not in capsys.readouterr().err


def test_workspace_opens_once_with_branch_local_schema(control: GatewayControl, monkeypatch) -> None:
    opened: list[bool] = []
    original = gateway_module.GatewayControl._open

    def counting(entry: Any, slot: Any = None) -> Any:
        if (slot or entry.control).context is None:
            opened.append(True)
        return original(entry, slot)

    monkeypatch.setattr(GatewayControl, "_open", staticmethod(counting))
    _call(control, "list_branches")
    _call(control, "list_branches")
    assert opened == [True]
    context = control._workspaces["local"].control.context
    assert context.stores["app"]._backend.enable_schema_branching is True
    assert context.atomic_merge_enabled


def test_arguments_are_checked_before_the_workspace_opens(tmp_path: Path) -> None:
    control = GatewayControl({"workspaces": {"w": {"stores": {"app": {
        "data_url": "postgresql://user:secret@127.0.0.1:1/none"}}}}})
    assert _call(control, "list_branches", workspace="w", store="nope")[0] == 404
    assert _call(control, "diff", workspace="w", left="main")[0] == 400
    assert control._workspaces["w"].control.context is None


def test_multi_store_merges_need_merge_tables(tmp_path: Path) -> None:
    metadata = f"sqlite:///{tmp_path / 'metadata.sqlite'}"
    stores = {
        name: {"data_url": f"sqlite:///{tmp_path / name}.sqlite", "metadata_url": metadata}
        for name in ("one", "two")
    }
    control = GatewayControl({"workspaces": {"w": {"stores": stores}}})
    status, body = _call(control, "diff", workspace="w", left="main", right="feature")
    assert status == 400 and "merge_tables" in body["error"]


@pytest.mark.xfail(strict=True, reason=(
    "The gateway's stores keep metadata in a separate database, and the Python API does not yet "
    "open split stores with branch-local schema (ChronosBranchContext.from_database_adapter)."))
def test_split_metadata_store_as_the_gateway_configures_it(tmp_path: Path) -> None:
    control = _control(tmp_path, metadata_url=f"sqlite:///{tmp_path / 'metadata.sqlite'}")
    try:
        assert _call(control, "list_branches") == (200, ["main"])
    finally:
        control.close()


def _shared_control(tmp_path: Path) -> GatewayControl:
    entry = {"data_url": f"sqlite:///{tmp_path / 'shared.sqlite'}"}
    workspace = {"schema_branching": False, "stores": {"app": entry}}
    return GatewayControl(json.dumps({"workspaces": {"shared": workspace}}))


def test_shared_structure_ddl_creates_and_registers_for_every_branch(tmp_path: Path) -> None:
    control = _shared_control(tmp_path)
    try:
        ddl = partial(_call, control, "apply_ddl", workspace="shared", store="app")
        create = 'CREATE TABLE IF NOT EXISTS "hb_note" ("objectId" TEXT NOT NULL, name TEXT, PRIMARY KEY ("objectId"))'
        assert ddl(sql=create) == (200, {"tag": "CREATE TABLE", "created": True})
        assert ddl(sql=create) == (200, {"tag": "CREATE TABLE", "created": False})
        status, body = ddl(sql='CREATE TABLE "hb_note" ("objectId" TEXT PRIMARY KEY)')
        assert status == 400 and body["sqlstate"] == "42P07"
        # A partial index becomes a plain index on the same columns.
        index = 'CREATE INDEX IF NOT EXISTS hb_note_name ON "hb_note" (name) WHERE name IS NOT NULL'
        assert ddl(sql=index) == (200, {"tag": "CREATE INDEX", "created": True})
        assert ddl(sql=index) == (200, {"tag": "CREATE INDEX", "created": False})
        status, info = _call(control, "table_info", workspace="shared", store="app", table="hb_note")
        assert status == 200 and info["registered"] and info["primary_key"] == ["objectId"]
        assert [(item["name"], item["columns"]) for item in info["indexes"]] == [("hb_note_name", ["name"])]

        # The table exists on every branch, including ones created before it.
        # Client DDL ran on its own open workspace, apart from versioning calls.
        workspace = control._open(control._workspaces["shared"])
        assert control._workspaces["shared"].ddl.context is not None
        assert control._workspaces["shared"].ddl.context is not workspace
        workspace.create_branch("agent")
        workspace.stores["app"].checkout("agent").execute(
            "INSERT INTO hb_note (\"objectId\", name) VALUES ('n1', 'note')")
        assert workspace.stores["app"].checkout("main").query("SELECT name FROM hb_note") == []
        assert workspace.stores["app"].checkout("agent").query("SELECT name FROM hb_note") == [{"name": "note"}]

        for sql, sqlstate in [
            ("CREATE TABLE keyless (id TEXT)", "0A000"),
            ("CREATE UNIQUE INDEX u ON hb_note (name)", "0A000"),
            ("CREATE INDEX ON hb_note (lower(name))", "0A000"),
            ("CREATE INDEX ON missing (id)", "42P01"),
            ("DROP TABLE hb_note", "0A000"),
            ("CREATE TABLE other.t (id TEXT PRIMARY KEY)", "0A000"),
        ]:
            status, body = ddl(sql=sql)
            assert status == 400 and body["sqlstate"] == sqlstate, (sql, body)
    finally:
        control.close()


def test_apply_ddl_is_refused_with_branch_local_schema(control: GatewayControl) -> None:
    status, body = _call(control, "apply_ddl", store="app", sql="CREATE TABLE t (id TEXT PRIMARY KEY)")
    assert status == 400 and "shared table structure" in body["error"]


@pytest.fixture
def postgres_url() -> Any:
    """A fresh PostgreSQL database, when CHRONOS_CLI_TEST_POSTGRES_ADMIN_URL names a server."""
    import os
    from urllib.parse import urlsplit, urlunsplit
    from uuid import uuid4

    admin_url = os.environ.get("CHRONOS_CLI_TEST_POSTGRES_ADMIN_URL")
    if not admin_url:
        pytest.skip("Set CHRONOS_CLI_TEST_POSTGRES_ADMIN_URL to test PostgreSQL schemas")
    psycopg = pytest.importorskip("psycopg")
    name = f"chronos_schema_test_{uuid4().hex}"
    with psycopg.connect(admin_url, autocommit=True) as admin:
        admin.execute(f'CREATE DATABASE "{name}"')
        try:
            yield urlunsplit(urlsplit(admin_url)._replace(path=f"/{name}"))
        finally:
            admin.execute(f'DROP DATABASE "{name}" WITH (FORCE)')


def test_shared_structure_schemas_and_search_path(postgres_url: str) -> None:
    workspace = {"schema_branching": False, "stores": {"app": {"data_url": postgres_url}}}
    control = GatewayControl(json.dumps({"workspaces": {"shared": workspace}}))
    try:
        ddl = partial(_call, control, "apply_ddl", workspace="shared", store="app")
        assert ddl(sql='CREATE SCHEMA "ws1"') == (200, {"tag": "CREATE SCHEMA", "created": True})
        assert ddl(sql='CREATE SCHEMA IF NOT EXISTS "ws1"') == (200, {"tag": "CREATE SCHEMA", "created": False})
        status, body = ddl(sql='CREATE SCHEMA "ws1"')
        assert status == 400 and body["sqlstate"] == "42P06"

        # An explicitly qualified table, and an unqualified one placed by search_path.
        assert ddl(sql='CREATE TABLE "ws1"."heavenbase_backend" ("provider" TEXT PRIMARY KEY)')[0] == 200
        assert ddl(sql='CREATE TABLE notes (id TEXT PRIMARY KEY, body TEXT)', search_path=["ws1", "public"])[0] == 200
        assert ddl(sql='CREATE INDEX notes_body ON notes (body)', search_path=["ws1"])[0] == 200
        for table in ("ws1.heavenbase_backend", "ws1.notes"):
            status, info = _call(control, "table_info", workspace="shared", store="app", table=table)
            assert status == 200 and info["registered"], (table, info)
        _, info = _call(control, "table_info", workspace="shared", store="app", table="ws1.notes")
        assert [index["name"] for index in info["indexes"]] == ["ws1.notes_body"]
        # The same index name in another schema is a different index, as in PostgreSQL.
        assert ddl(sql='CREATE SCHEMA ws2')[0] == 200
        assert ddl(sql='CREATE TABLE notes (id TEXT PRIMARY KEY, body TEXT)', search_path=["ws2"])[0] == 200
        assert ddl(sql='CREATE INDEX notes_body ON notes (body)', search_path=["ws2"]) == (
            200, {"tag": "CREATE INDEX", "created": True})
        assert not _call(control, "table_info", workspace="shared", store="app", table="notes")[1]["registered"]
    finally:
        control.close()


def test_keep_branch_atomic_merge_lets_a_long_lived_branch_merge_again(tmp_path: Path) -> None:
    # Merges need shared table structure (the native engine has no schema-branching merge).
    control = _shared_control(tmp_path)
    try:
        call = partial(_call, control, workspace="shared")
        assert call("apply_ddl", store="app", sql="CREATE TABLE orders (id INTEGER PRIMARY KEY, state TEXT)")[0] == 200
        workspace = control._open(control._workspaces["shared"])
        app = workspace.stores["app"]
        app.checkout("main").execute("INSERT INTO orders (id, state) VALUES (1, 'new')")
        workspace.create_branch("agent")
        state = lambda branch: app.checkout(branch).query("SELECT state FROM orders")[0]["state"]  # noqa: E731
        set_state = lambda branch, value: app.checkout(branch).execute(  # noqa: E731
            "UPDATE orders SET state = :state WHERE id = 1", {"state": value})

        set_state("agent", "paid")
        status, result = call("merge_atomic", source="agent", target="main", operation_id="m1", keep_branch=True)
        assert status == 200 and (result["status"], result["selected"]) == ("committed", 1), result
        assert state("main") == "paid"
        # The branch continues from the merged main: syncing back changes nothing ...
        status, result = call("merge_atomic", source="main", target="agent", operation_id="sync")
        assert status == 200 and (result["status"], result["selected"]) == ("noop", 0), result
        # ... and its next change merges without a conflict.
        set_state("agent", "shipped")
        status, result = call("merge_atomic", source="agent", target="main", operation_id="m2", keep_branch=True)
        assert status == 200 and (result["status"], result["selected"]) == ("committed", 1), result
        assert state("main") == "shipped"

        # Without keep_branch the merge is unchanged: the fork point stays the
        # base, so the second merge conflicts.
        workspace.create_branch("plain")
        set_state("plain", "a")
        assert call("merge_atomic", source="plain", target="main", operation_id="p1")[1]["status"] == "committed"
        set_state("main", "b")
        set_state("plain", "c")
        status, body = call("merge_atomic", source="plain", target="main", operation_id="p2")
        assert status == 400 and "conflict" in body["error"], body
    finally:
        control.close()


def test_shared_structure_unique_is_enforced_per_branch_with_a_per_schema_index(postgres_url: str) -> None:
    """UNIQUE is declared to Chronos, indexed under a per-schema name, and enforced per branch."""
    workspace = {"schema_branching": False, "stores": {"app": {"data_url": postgres_url}}}
    control = GatewayControl(json.dumps({"workspaces": {"shared": workspace}}))
    try:
        ddl = partial(_call, control, "apply_ddl", workspace="shared", store="app")
        create = ('CREATE TABLE "agent-skill" ("objectId" TEXT COLLATE "C" NOT NULL, '
                  '"slug" TEXT COLLATE "C" UNIQUE, "version" TEXT, PRIMARY KEY ("objectId"))')
        for schema in ("ws_a", "ws_b"):  # the same table in two schemas must not collide
            assert ddl(sql=f'CREATE SCHEMA "{schema}"')[0] == 200
            assert ddl(sql=create, search_path=[schema]) == (200, {"tag": "CREATE TABLE", "created": True})
            status, info = _call(control, "table_info", workspace="shared", store="app", table=f"{schema}.agent-skill")
            assert status == 200 and [(i["name"], i["columns"]) for i in info["indexes"]] == [
                (f"{schema}.agent-skill_slug_key", ["slug"])]
        assert ddl(sql="CREATE TABLE pairs (id TEXT PRIMARY KEY, a TEXT, b TEXT, UNIQUE (a, b))")[0] == 200
        _, info = _call(control, "table_info", workspace="shared", store="app", table="pairs")
        assert [(i["name"], i["columns"]) for i in info["indexes"]] == [("pairs_a_b_key", ["a", "b"])]

        workspace_context = control._open(control._workspaces["shared"])
        app = workspace_context.stores["app"]
        assert [(c.table, c.name, c.columns) for c in app.list_unique_constraints()] == [
            ("pairs", "pairs_a_b_key", ("a", "b")),
            ("ws_a.agent-skill", "agent-skill_slug_key", ("slug",)),
            ("ws_b.agent-skill", "agent-skill_slug_key", ("slug",)),
        ]
        session = app.checkout("main")
        with pytest.raises(UniqueViolationError) as raised:
            session.upsert_rows("ws_a.agent-skill", [{"objectId": "1", "slug": "same"}, {"objectId": "2", "slug": "same"}])
        assert raised.value.sqlstate == "23505"
        assert session.query('SELECT "objectId" FROM ws_a."agent-skill"') == []
        # Each schema's table is its own; another branch may hold the same slug.
        session.upsert_rows("ws_a.agent-skill", [{"objectId": "1", "slug": "same"}])
        session.upsert_rows("ws_b.agent-skill", [{"objectId": "1", "slug": "same"}])
        workspace_context.create_branch("agent")
        app.checkout("agent").upsert_rows("ws_a.agent-skill", [{"objectId": "1", "slug": "other"}])
        app.checkout("agent").upsert_rows("ws_a.agent-skill", [{"objectId": "2", "slug": "same"}])
        with pytest.raises(UniqueViolationError):
            session.upsert_rows("ws_a.agent-skill", [{"objectId": "3", "slug": "same"}])
    finally:
        control.close()


def test_control_sees_a_table_that_client_ddl_created_after_it_opened(tmp_path: Path) -> None:
    # Client DDL runs on its own open workspace, so the versioning workspace,
    # opened earlier, must not keep an old list of tables for diff and merges.
    control = _shared_control(tmp_path)
    try:
        call = partial(_call, control, workspace="shared")
        assert call("list_branches")[0] == 200  # opens the versioning workspace first
        assert call("apply_ddl", store="app", sql="CREATE TABLE notes (id INTEGER PRIMARY KEY, v TEXT)")[0] == 200
        workspace = control._open(control._workspaces["shared"])
        workspace.create_branch("agent")
        workspace.stores["app"].checkout("agent").execute("INSERT INTO notes (id, v) VALUES (1, 'a')")
        status, diff = call("diff", left="main", right="agent")
        assert status == 200 and "notes" in json.dumps(diff), diff
        status, preview = call("merge_atomic_preview", source="agent", target="main")
        assert status == 200 and "notes" in json.dumps(preview), (status, preview)
        applied = call("merge_atomic", source="agent", target="main", operation_id="op1",
                       preview_token=preview.get("preview_token"))
        assert applied[0] == 200, applied
        assert workspace.stores["app"].checkout("main").query("SELECT v FROM notes") == [{"v": "a"}]
    finally:
        control.close()
