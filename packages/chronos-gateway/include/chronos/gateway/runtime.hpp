#pragma once

#include "chronos/gateway/access_grant_registry.hpp"
#include "chronos/gateway/principal_registry.hpp"
#include "chronosfs_fuse.hpp"
#include "interval_data_plane.hpp"

#include <chrono>
#include <condition_variable>
#include <memory>
#include <mutex>
#include <optional>
#include <string>
#include <unordered_map>
#include <unordered_set>
#include <vector>

namespace chronos::gateway {

struct StoreConfig {
    std::string data_url;
    std::string metadata_url;
};

struct FilesystemConfig {
    std::string data_url;
    std::string metadata_url;
    std::int64_t block_size = 1024 * 1024;
};

struct WorkspaceConfig {
    std::unordered_map<std::string, StoreConfig> postgres_stores;
    std::optional<FilesystemConfig> filesystem;
    // Branch-local schema: each branch has its own table structure, and SQL
    // clients may run DDL on their branch. When false, table structure is
    // shared by every branch (as in the CLI): tables are created and
    // registered through the control API, and branches can be merged.
    bool schema_branching = true;
};

// This is the protocol-facing form of ChronosWorkspaceContext.create_branch:
// the workspace names the coordinated stores and branch_id names their shared
// Chronos branch. The remaining fields only narrow what a sandbox may access.
struct CreateBranchRequest {
    std::string workspace;
    std::string from_branch;
    // Creates the branch from a checkpoint instead of from_branch (long-lived only).
    std::optional<std::string> from_checkpoint;
    std::string branch_id;
    std::unordered_set<std::string> postgres_stores;
    FilesystemAccess filesystem_access = FilesystemAccess::None;
    // Sandboxes always expire. A long-lived branch's access never expires when
    // ttl is empty; the branch itself is never reclaimed.
    std::optional<std::chrono::seconds> ttl{std::chrono::seconds(3600)};
    // A sandbox is a terminal branch owned by its access grant and deleted when
    // the grant is reclaimed. Otherwise the branch is long-lived: it can be
    // branched from and merged, and its access can be reissued.
    bool sandbox = true;
    std::string metadata_json = "{}";
};

// Access to an existing long-lived branch, replacing any previous access.
struct BranchAccessRequest {
    std::string workspace;
    std::string branch_id;
    std::unordered_set<std::string> postgres_stores;
    FilesystemAccess filesystem_access = FilesystemAccess::None;
    std::optional<std::chrono::seconds> ttl;
};

struct ProvisionedBranch {
    std::string workspace;
    std::string branch_id;
    // Empty for a long-lived branch created without data access.
    std::optional<AccessGrant> access_grant;
    std::string database_credential;
};

class SqlBranchSession {
  public:
    SqlBranchSession(
        std::unique_ptr<chronos::native::NativeBranchStore> store,
        chronos::native::NativeBranchSession session,
        AccessGrant grant);
    ~SqlBranchSession();
    SqlBranchSession(SqlBranchSession &&) noexcept;
    SqlBranchSession &operator=(SqlBranchSession &&) noexcept;
    SqlBranchSession(const SqlBranchSession &) = delete;
    SqlBranchSession &operator=(const SqlBranchSession &) = delete;

    chronos::native::NativeBranchSession &session() { return session_; }
    const AccessGrant &access_grant() const { return access_grant_; }
    // False when the workspace shares one table structure across branches;
    // SQL clients then may not change table structure on a branch.
    bool schema_branching() const { return schema_branching_; }
    // The connection's PostgreSQL search_path ("$user" dropped); empty means
    // the default, where names resolve as written.
    const std::vector<std::string> &search_path() const { return search_path_; }
    void set_search_path(std::vector<std::string> schemas) {
        session_.set_search_path(schemas);
        search_path_ = std::move(schemas);
    }
    void set_schema_branching(bool enabled) { schema_branching_ = enabled; }

    const std::string &workspace() const { return access_grant_.workspace; }
    const std::string &branch() const { return access_grant_.branch; }
    const std::string &store_alias() const { return store_alias_; }
    // Set when a principal (stable login) opened the session; empty for an
    // access grant. A principal session's access_grant() carries only its
    // workspace, branch, and database: it has no grant id or credential.
    const std::optional<std::string> &principal() const { return principal_; }
    std::uint64_t credential_version() const { return credential_version_; }
    // The branch chosen at login; RESET chronos.branch returns to it.
    const std::string &startup_branch() const { return startup_branch_; }
    // Writes are refused while true (a read-only branch of a principal).
    bool read_only() const { return read_only_; }
    void set_read_only(bool read_only) { read_only_ = read_only; }
    // The runtime's move count for this branch when the session opened (see
    // GatewayRuntime::branch_generation).
    std::uint64_t branch_generation() const { return branch_generation_; }

  private:
    friend class GatewayRuntime;
    // The session borrows driver state owned by the store, so destruction order
    // must keep the store alive until after the session is gone.
    std::unique_ptr<chronos::native::NativeBranchStore> store_;
    chronos::native::NativeBranchSession session_;
    AccessGrant access_grant_;
    bool schema_branching_ = true;
    std::vector<std::string> search_path_;
    std::string store_alias_;
    std::optional<std::string> principal_;
    std::uint64_t credential_version_ = 0;
    std::string startup_branch_;
    bool read_only_ = false;
    std::uint64_t branch_generation_ = 0;
};

class GatewayRuntime {
  public:
    explicit GatewayRuntime(
        std::chrono::seconds recovery_window = std::chrono::minutes(10),
        AccessGrantRegistry::Clock clock = [] { return std::chrono::system_clock::now(); });

    void add_workspace(const std::string &name, const WorkspaceConfig &config);
    ProvisionedBranch create_branch(const CreateBranchRequest &request);
    ProvisionedBranch issue_branch_access(const BranchAccessRequest &request);
    chronos::native::NativeBranchInfo branch_info(
        const std::string &workspace,
        const std::string &branch_id);
    // Deletes a long-lived (or grantless) branch now and retires its access.
    void delete_long_lived_branch(
        const std::string &workspace,
        const std::string &branch_id);
    static bool is_sandbox_metadata(const std::string &metadata_json);
    AccessGrant attach_branch(
        const std::string &workspace,
        const std::string &branch_id,
        const std::string &sandbox_id,
        const std::string &sandbox_ip);
    AccessGrant close_branch(
        const std::string &workspace,
        const std::string &branch_id);
    // Opens a SQL connection's branch session. `user` is an access grant id
    // (grants are checked first) or a principal name; `database` is a store
    // alias, or "workspace/alias" when a principal name is ambiguous.
    // `requested_branch` (startup option chronos.branch) selects a principal's
    // branch instead of its default; a grant accepts only its own branch.
    std::unique_ptr<SqlBranchSession> open_postgres(
        const std::string &user,
        const std::string &credential,
        const std::string &database,
        const std::optional<std::string> &requested_branch = std::nullopt);
    // Re-checks an open session before each statement: the grant must still
    // be active, or the principal must still exist with the same password and
    // allow the branch. Refreshes the session's read-only flag.
    void recheck_postgres(
        SqlBranchSession &session,
        const std::string &user,
        const std::string &credential,
        const std::string &database);
    // A principal session on another allowed branch, keeping the session's
    // search_path and login. Throws PermissionDenied for a grant session or a
    // branch the principal may not use.
    std::unique_ptr<SqlBranchSession> switch_postgres_branch(
        const SqlBranchSession &current,
        const std::string &branch);
    // How many times this gateway has moved the branch's head in place
    // (branch reset, keep-branch merge). A session opened at an older count
    // reads the branch's earlier state and must be reopened.
    std::uint64_t branch_generation(const std::string &workspace, const std::string &branch) const;
    void note_branch_moved(const std::string &workspace, const std::string &branch);
    // A control operation that moves a branch (reset, rebase, merge) brackets
    // its work with these. The move is recorded (note_branch_moved) before the
    // end, and a SQL transaction that would start on the branch in between
    // waits (wait_branch_moves): otherwise it could start on the new state
    // after the engine let it, and then meet the move's record as if the move
    // had happened under it.
    void begin_branch_move(const std::string &workspace, const std::string &branch);
    void end_branch_move(const std::string &workspace, const std::string &branch);
    void wait_branch_moves(const std::string &workspace, const std::string &branch,
                           std::chrono::milliseconds limit);
    // The same branch reopened at its current state, keeping the session's
    // login, permissions, and search_path.
    std::unique_ptr<SqlBranchSession> refresh_postgres(const SqlBranchSession &current);

    chronos::native::NativeChronosFilesystem &authorize_filesystem(
        const std::string &export_id,
        const std::string &source_ip,
        bool write,
        AccessGrant *authorized_grant = nullptr);
    chronos::native::NativeChronosFilesystem &authorize_filesystem_capability(
        const std::string &export_id,
        bool write,
        AccessGrant *authorized_grant = nullptr);

    std::vector<AccessGrant> expire_due();
    std::vector<AccessGrant> reclaim_due();
    AccessGrantRegistry &access_grants() { return access_grants_; }
    PrincipalRegistry &principals() { return principals_; }
    // The workspace's PostgreSQL store aliases (for principal database URLs).
    std::vector<std::string> postgres_store_aliases(const std::string &workspace) const;

  private:
    struct Workspace {
        WorkspaceConfig config;
        std::unique_ptr<chronos::native::NativeBranchStore> control_store;
        std::unique_ptr<chronos::native::NativeChronosFilesystem> filesystem;
        std::mutex control_mutex;
    };

    static void validate_workspace(const std::string &name, const WorkspaceConfig &config);
    std::shared_ptr<Workspace> workspace(const std::string &name) const;
    void delete_branch(const AccessGrant &grant);
    void delete_branch(Workspace &target, const std::string &branch_id);
    ProvisionedBranch grant_access(const AccessGrantSpec &spec, bool reissue);
    std::unique_ptr<SqlBranchSession> checkout_postgres(
        const Workspace &target,
        const std::string &store_alias,
        const std::string &branch,
        AccessGrant grant);

    AccessGrantRegistry access_grants_;
    PrincipalRegistry principals_;
    mutable std::mutex workspaces_mutex_;
    std::unordered_map<std::string, std::shared_ptr<Workspace>> workspaces_;
    mutable std::mutex branch_generations_mutex_;
    std::unordered_map<std::string, std::uint64_t> branch_generations_;
    std::unordered_map<std::string, int> branch_moves_in_flight_;
    std::condition_variable branch_moves_settled_;
};

} // namespace chronos::gateway
