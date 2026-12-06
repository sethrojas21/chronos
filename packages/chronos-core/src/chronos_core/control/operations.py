"""Workspace versioning operations, defined once for every Chronos front end.

Each function calls the workspace (or one named store's) Python API. The CLI
commands and the gateway's control routes both call these functions, so the two
front ends behave identically. Policies are API values (None for the API's
default).
"""
from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from chronos_core.branching import MergeResolution
    from chronos_core.workspace import ChronosWorkspaceContext


def list_branches(workspace: ChronosWorkspaceContext, store: str | None = None) -> Any:
    """Branch names across the workspace, or one store's branch records with metadata."""
    return workspace.list_branches() if store is None else workspace.stores[store].list_branches()


def create_branch(workspace: ChronosWorkspaceContext, name: str, from_branch: str = "main",
                  metadata: dict[str, Any] | None = None) -> Any:
    return workspace.create_branch(name, from_branch=from_branch, metadata=metadata)


def create_branch_from_checkpoint(workspace: ChronosWorkspaceContext, name: str, checkpoint: str) -> Any:
    return workspace.create_branch_from_checkpoint(name, checkpoint)


def reset_branch(workspace: ChronosWorkspaceContext, branch: str, checkpoint: str) -> Any:
    """Move a branch back to a checkpoint in place, keeping its name and metadata."""
    return workspace.reset_branch(branch, checkpoint)


def default_policy(resolution: Any) -> str:
    """The policy for a merge that names none: manual_review when a resolution is given."""
    return "abort_on_conflict" if resolution is None else "manual_review"


def parse_resolution(workspace: ChronosWorkspaceContext, value: Any) -> dict[str, MergeResolution] | None:
    """Turn {"<store>": {"<conflict_id>": "source"|"target"}} into per-store merge resolutions."""
    from chronos_core.branching import BranchingError, MergeResolution

    if value is None:
        return None
    if not isinstance(value, dict):
        raise BranchingError("resolution must be an object keyed by store name")
    known = set(workspace.stores) | ({"filesystem"} if workspace.filesystem is not None else set())
    result: dict[str, MergeResolution] = {}
    for store, choices in value.items():
        if store not in known:
            raise BranchingError(f"resolution names an unknown store: {store}")
        if not isinstance(choices, dict) or not all(
            isinstance(key, str) and isinstance(choice, str) for key, choice in choices.items()
        ):
            raise BranchingError(f"resolution for store {store} must map conflict ids to 'source' or 'target'")
        result[store] = MergeResolution(dict(choices))
    return result


def rebase_branch(workspace: ChronosWorkspaceContext, branch: str, onto: str = "main", *,
                  resolution: dict[str, MergeResolution] | None = None, policy: str | None = None) -> Any:
    """Replay a branch's unmerged work on top of onto; returns the merge result."""
    return workspace.rebase_branch(branch, onto, resolution=resolution, policy=policy)


def update_branch_metadata(workspace: ChronosWorkspaceContext, store: str, name: str,
                           metadata: dict[str, Any]) -> Any:
    return workspace.stores[store].update_branch_metadata(name, metadata)


def delete_branch(workspace: ChronosWorkspaceContext, name: str) -> Any:
    return workspace.delete_branch(name)


def create_checkpoint(workspace: ChronosWorkspaceContext, name: str, branch: str = "main",
                      metadata: dict[str, Any] | None = None) -> Any:
    return workspace.create_checkpoint(name, branch=branch, metadata=metadata)


def list_checkpoints(workspace: ChronosWorkspaceContext, store: str, branch: str | None = None,
                     metadata_filter: dict[str, Any] | None = None) -> Any:
    return workspace.stores[store].list_checkpoints(branch, metadata_filter)


def diff(workspace: ChronosWorkspaceContext, left: str, right: str) -> Any:
    return workspace.diff(left, right)


def merge_preview(workspace: ChronosWorkspaceContext, source: str, target: str, policy: str | None) -> Any:
    return workspace.merge_preview(source, target, policy=policy)


def merge_apply(workspace: ChronosWorkspaceContext, source: str, target: str, policy: str | None,
                keep_branch: bool = False, resolution: dict[str, MergeResolution] | None = None) -> Any:
    """Merge source into target; keep_branch then continues source from the merged target."""
    if keep_branch:
        return workspace.merge_apply(source, target, resolution, policy=policy, keep_branch=True)
    return workspace.merge_apply(source, target, resolution, policy=policy)


def merge_atomic_preview(workspace: ChronosWorkspaceContext, source: str, target: str,
                         policy: str | None) -> Any:
    return workspace.merge_atomic_preview(source, target, policy=policy)


def merge_atomic(workspace: ChronosWorkspaceContext, source: str, target: str, *, operation_id: str,
                 preview_token: str | None = None, policy: str | None = None,
                 keep_branch: bool = False, resolution: dict[str, MergeResolution] | None = None) -> Any:
    """Merge source into target atomically; keep_branch then continues source from the merged target."""
    options: dict[str, Any] = {"keep_branch": True} if keep_branch else {}
    return workspace.merge_atomic(
        source, target, operation_id=operation_id, preview_token=preview_token, policy=policy,
        resolution=resolution, **options,
    )


def create_table(workspace: ChronosWorkspaceContext, store: str, sql: str) -> Any:
    """Run one ordinary CREATE TABLE on the store, as `chronos table create` does.

    UNIQUE is taken out of the physical table and declared to Chronos, which
    enforces it within each branch once the table is registered. A statement
    without UNIQUE runs exactly as written.
    """
    from chronos_core.control.ddl import split_unique

    database = workspace.stores[store]
    dialect = getattr(database.db, "dialect", "sqlite")
    split = split_unique(sql, "postgres" if dialect == "postgres" else "sqlite")
    database.db.execute(split.sql)
    result = database.db.commit()
    for columns in split.unique_columns:
        database.declare_unique(split.table, list(columns))
    return result


def register_table(workspace: ChronosWorkspaceContext, store: str, table: str, primary_key: list[str],
                   unique: list[list[str]] | None = None) -> Any:
    """Register a table; unique lists column sets kept unique within each branch."""
    if unique:
        return workspace.stores[store].register_table(table, primary_key, unique=unique)
    return workspace.stores[store].register_table(table, primary_key)


def create_index(workspace: ChronosWorkspaceContext, store: str, table: str, columns: list[str],
                 name: str | None = None) -> Any:
    return workspace.stores[store].create_index(table, columns, name)


def table_info(workspace: ChronosWorkspaceContext, store: str, table: str) -> Any:
    return workspace.stores[store].describe_table(table)
