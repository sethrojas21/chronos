// Concurrent clients and control operations on a shared-structure workspace
// (the kind merges need), against PostgreSQL:
//   * a client's CREATE TABLE inside its open transaction must not wait on a
//     control operation that is itself waiting for that transaction to end;
//   * a control operation that waits for open client transactions gives up
//     after a bounded wait with a clear error, and works once they end;
//   * an open connection outside a transaction sees a merge into its branch;
//   * a statement that meets a merge publishing into its branch waits for it;
//   * a transaction that starts while its branch is being moved waits for it;
//   * diff sees a table that a client created after the control workspace opened.
// Set CHRONOS_GATEWAY_TEST_POSTGRES_DATA_URL and
// CHRONOS_GATEWAY_TEST_POSTGRES_METADATA_URL (empty databases) to run it. It
// also needs the chronos_core package for the embedded Python control.
#include "chronos/gateway/control_server.hpp"
#include "chronos/gateway/postgres_server.hpp"

#include <boost/asio.hpp>
#include <boost/beast.hpp>
#include <libpq-fe.h>
#include <nlohmann/json.hpp>

#include <atomic>
#include <chrono>
#include <cstdlib>
#include <future>
#include <iostream>
#include <memory>
#include <string>
#include <thread>
#include <unistd.h>

using chronos::gateway::ControlServer;
using chronos::gateway::CreateBranchRequest;
using chronos::gateway::GatewayRuntime;
using chronos::gateway::ListenAddress;
using chronos::gateway::PostgresServer;
using chronos::gateway::StoreConfig;
using chronos::gateway::WorkspaceConfig;
using chronos::native::NativeBranchStore;

namespace {

namespace asio = boost::asio;
namespace beast = boost::beast;
namespace http = beast::http;
using tcp = asio::ip::tcp;
using Json = nlohmann::json;
using namespace std::chrono_literals;

// A stuck call cannot be joined, so a failure ends the process at once.
void check(bool condition, const std::string &message) {
    if (!condition) {
        std::cerr << "FAILED: " << message << '\n';
        std::_Exit(1);
    }
}

std::uint16_t unused_port() {
    asio::io_context io;
    tcp::acceptor acceptor(io, {asio::ip::make_address("127.0.0.1"), 0});
    return acceptor.local_endpoint().port();
}

struct Reply {
    unsigned status = 0;
    Json body;
};

Reply send(http::verb method, std::uint16_t port, const std::string &target, const Json &body = Json::object()) {
    asio::io_context io;
    tcp::socket socket(io);
    // The server thread may not be listening yet.
    for (int attempt = 0;; ++attempt) {
        boost::system::error_code error;
        socket.connect({asio::ip::make_address("127.0.0.1"), port}, error);
        if (!error) break;
        check(attempt < 100, "the control server did not accept connections");
        socket.close();
        std::this_thread::sleep_for(50ms);
    }
    http::request<http::string_body> outgoing(method, target, 11);
    outgoing.set(http::field::host, "127.0.0.1");
    outgoing.set(http::field::authorization, "Bearer controller-test");
    outgoing.set(http::field::content_type, "application/json");
    outgoing.body() = body.dump();
    outgoing.prepare_payload();
    http::write(socket, outgoing);
    beast::flat_buffer buffer;
    http::response<http::string_body> incoming;
    http::read(socket, buffer, incoming);
    return {static_cast<unsigned>(incoming.result_int()), Json::parse(incoming.body(), nullptr, false)};
}

Reply post(std::uint16_t port, const std::string &target, const Json &body) {
    return send(http::verb::post, port, target, body);
}

struct ConnectionDeleter {
    void operator()(PGconn *connection) const { if (connection) PQfinish(connection); }
};
using Connection = std::unique_ptr<PGconn, ConnectionDeleter>;
struct ResultDeleter {
    void operator()(PGresult *result) const { if (result) PQclear(result); }
};
using Result = std::unique_ptr<PGresult, ResultDeleter>;

Connection connect(std::uint16_t port, const std::string &user, const std::string &password,
                   const std::string &branch) {
    const std::string info = "host=127.0.0.1 port=" + std::to_string(port) + " user=" + user +
        " password=" + password + " dbname='shared/app' sslmode=disable connect_timeout=5" +
        " options='-c chronos.branch=" + branch + "'";
    for (int attempt = 0; attempt < 100; ++attempt) {
        Connection connection(PQconnectdb(info.c_str()));
        if (PQstatus(connection.get()) == CONNECTION_OK) return connection;
        std::this_thread::sleep_for(50ms);
    }
    Connection failed(PQconnectdb(info.c_str()));
    check(false, PQerrorMessage(failed.get()));
    return failed;
}

void run(PGconn *connection, const std::string &sql) {
    Result result(PQexec(connection, sql.c_str()));
    const auto status = PQresultStatus(result.get());
    check(status == PGRES_COMMAND_OK || status == PGRES_TUPLES_OK,
          sql + ": " + PQresultErrorMessage(result.get()));
}

std::string ids(PGconn *connection, const std::string &table) {
    Result result(PQexec(connection, ("SELECT id FROM " + table + " ORDER BY id").c_str()));
    check(PQresultStatus(result.get()) == PGRES_TUPLES_OK,
          table + ": " + PQresultErrorMessage(result.get()));
    std::string joined;
    for (int row = 0; row < PQntuples(result.get()); ++row) {
        joined += (row ? "," : "") + std::string(PQgetvalue(result.get(), row, 0));
    }
    return joined;
}

// Runs a call on another thread and fails the test if it takes longer than
// the limit, since a deadlock would otherwise hang the suite.
template <typename Function>
auto within(std::chrono::seconds limit, const std::string &what, Function function) {
    auto done = std::make_shared<std::promise<decltype(function())>>();
    auto future = done->get_future();
    std::thread([done, function]() mutable { done->set_value(function()); }).detach();
    check(future.wait_for(limit) == std::future_status::ready, what + " did not finish: deadlock");
    return future.get();
}

} // namespace

int main() {
    const char *data = std::getenv("CHRONOS_GATEWAY_TEST_POSTGRES_DATA_URL");
    const char *metadata = std::getenv("CHRONOS_GATEWAY_TEST_POSTGRES_METADATA_URL");
    if (data == nullptr || metadata == nullptr) {
        std::cerr << "SKIP: set the CHRONOS_GATEWAY_TEST_POSTGRES_*_URL variables\n";
        return 77;
    }
    // A short wait for the bounded-wait case below.
    setenv("CHRONOS_SESSION_BARRIER_TIMEOUT_MS", "3000", 1);

    NativeBranchStore setup(data, metadata);
    setup.ensure(false);
    setup.execute_sql("CREATE TABLE items (id TEXT PRIMARY KEY, v TEXT)");
    setup.commit();
    setup.register_table("items", {"id"});

    GatewayRuntime runtime;
    WorkspaceConfig workspace;
    workspace.schema_branching = false;
    workspace.postgres_stores.emplace("app", StoreConfig{data, metadata});
    runtime.add_workspace("shared", workspace);
    chronos::gateway::PrincipalSpec spec;
    spec.name = "worker";
    spec.default_branch = "main";
    spec.branches = {"*"};
    const auto password = runtime.principals().create("shared", spec).password;

    const auto control_port = unused_port();
    const auto postgres_port = unused_port();
    ControlServer control(runtime, ListenAddress{"127.0.0.1", control_port},
                          ListenAddress{"127.0.0.1", postgres_port}, ListenAddress{"127.0.0.1", 12049},
                          "controller-test", {{"shared", workspace}});
    PostgresServer server(runtime, ListenAddress{"127.0.0.1", postgres_port});
    server.set_python_control(&control.python_control());
    std::thread control_thread([&] { control.run(); });
    std::thread server_thread([&] { server.run(); });

    const std::string base = "/v1/workspaces/shared/";
    auto branch = [&](const std::string &name) {
        const auto made = post(control_port, base + "branches",
                               {{"branch_id", name}, {"from_branch", "main"}, {"sandbox", false}});
        check(made.status == 201, "create branch " + name + ": " + made.body.dump());
    };
    // Preview, then apply, as Dhatus merges.
    auto merge = [&](const std::string &source, bool keep_branch) {
        const auto preview = post(control_port, base + "merges/atomic-preview",
                                  {{"source", source}, {"target", "main"}});
        check(preview.status == 200, "merge preview: " + preview.body.dump());
        return post(control_port, base + "merges/atomic-apply",
                    {{"source", source}, {"target", "main"}, {"keep_branch", keep_branch},
                     {"operation_id", "op-" + source},
                     {"preview_token", preview.body.at("preview_token")}});
    };

    // 1. A merge into main waits for the open transaction on main. That
    // transaction creates a table (DDL for every branch) while it waits.
    branch("feature-1");
    {
        auto feature = connect(postgres_port, "worker", password, "feature-1");
        run(feature.get(), "INSERT INTO items VALUES ('f1', 'feature')");
    }
    auto client = connect(postgres_port, "worker", password, "main");
    run(client.get(), "BEGIN");
    run(client.get(), "INSERT INTO items VALUES ('m1', 'main')");
    auto merging = std::async(std::launch::async, [&] { return merge("feature-1", false); });
    std::this_thread::sleep_for(1s);
    within(15s, "CREATE TABLE inside the open transaction", [&] {
        run(client.get(), "CREATE TABLE IF NOT EXISTS made_while_merging (id TEXT PRIMARY KEY)");
        return 0;
    });
    run(client.get(), "COMMIT");
    const auto merged = within(30s, "the merge", [&] { return merging.get(); });
    check(merged.status == 200, "the merge ends after the transaction: " + merged.body.dump());
    check(ids(connect(postgres_port, "worker", password, "main").get(), "items") == "f1,m1",
          "main holds both rows after the merge");

    // 2. A transaction that never ends makes the merge give up after a
    // bounded wait, with an error that says why; the retry then works.
    branch("feature-2");
    {
        auto feature = connect(postgres_port, "worker", password, "feature-2");
        run(feature.get(), "INSERT INTO items VALUES ('f2', 'feature')");
    }
    run(client.get(), "BEGIN");
    run(client.get(), "INSERT INTO items VALUES ('m2', 'main')");
    const auto started = std::chrono::steady_clock::now();
    const auto refused = within(30s, "the bounded merge wait", [&] { return merge("feature-2", false); });
    check(refused.status == 409 &&
              refused.body.dump().find("chronos_session_barrier_timeout") != std::string::npos,
          "a merge that cannot start reports the wait: " + std::to_string(refused.status) + " " +
              refused.body.dump());
    check(std::chrono::steady_clock::now() - started < 20s, "the wait is bounded");
    run(client.get(), "COMMIT");
    check(merge("feature-2", false).status == 200, "the merge works once the transaction ended");

    // 3. An open connection outside a transaction sees merges into its
    // branch, with the source branch deleted or kept.
    for (const bool keep : {false, true}) {
        const std::string name = keep ? "feature-keep" : "feature-gone";
        const std::string id = keep ? "k" : "g";
        branch(name);
        auto feature = connect(postgres_port, "worker", password, name);
        run(feature.get(), "INSERT INTO items VALUES ('" + id + "', 'merged')");
        const auto before = ids(client.get(), "items");
        check(before.find(id) == std::string::npos, "the row is on the branch only");
        check(merge(name, keep).status == 200, "merge " + name);
        check(ids(client.get(), "items").find(id) != std::string::npos,
              "an open connection on main sees the merge from " + name + ", read " +
                  ids(client.get(), "items"));
    }

    // 4. A statement that meets a merge publishing into its branch waits for
    // it, as PostgreSQL would, instead of failing. The merge is stood in for by
    // its marker row, which the engine checks and removes at the end.
    {
        Connection marker(PQconnectdb(metadata));
        check(PQstatus(marker.get()) == CONNECTION_OK, PQerrorMessage(marker.get()));
        run(marker.get(),
            "INSERT INTO _chronos_branch_transaction_commits (merge_segment_id, continuation_segment_id, "
            "target_branch_id, old_target_segment_id, participant_stores, created_at) "
            "VALUES (900000, 900001, 'main', 1, '[]', 'now')");
        auto writer = connect(postgres_port, "worker", password, "main");
        const auto begun = std::chrono::steady_clock::now();
        auto waiting = std::async(std::launch::async, [&] {
            run(writer.get(), "BEGIN");
            run(writer.get(), "INSERT INTO items VALUES ('w1', 'waited')");
            run(writer.get(), "COMMIT");
            return std::chrono::steady_clock::now() - begun;
        });
        std::this_thread::sleep_for(1s);
        check(waiting.wait_for(0s) == std::future_status::timeout,
              "a transaction start waits while a merge publishes into the branch");
        run(marker.get(), "DELETE FROM _chronos_branch_transaction_commits WHERE merge_segment_id = 900000");
        const auto waited = within(20s, "the waiting transaction", [&] { return waiting.get(); });
        check(waited >= 1s, "the transaction waited for the merge");
        check(ids(connect(postgres_port, "worker", password, "main").get(), "items").find("w1") !=
                  std::string::npos,
              "the write made after the wait is committed");
    }

    // 5. A transaction that starts while a control operation is moving its
    // branch waits for the move to be recorded, and then runs on the state the
    // move left: it is not told that the branch moved under it (SQLSTATE 40001).
    {
        auto reader = connect(postgres_port, "worker", password, "main");
        run(reader.get(), "SELECT 1");
        runtime.begin_branch_move("shared", "main");
        auto starting = std::async(std::launch::async, [&] {
            run(reader.get(), "BEGIN");
            run(reader.get(), "SELECT count(*) FROM items");
            run(reader.get(), "COMMIT");
            return 0;
        });
        std::this_thread::sleep_for(500ms);
        check(starting.wait_for(0s) == std::future_status::timeout, "a transaction start waits for a move");
        runtime.note_branch_moved("shared", "main");
        runtime.end_branch_move("shared", "main");
        within(20s, "the transaction after a move", [&] { return starting.get(); });
    }

    // 6. The versioning workspace, open since the merges above, sees a table
    // that a client creates later (client DDL runs on its own workspace).
    {
        branch("feature-late");
        auto feature = connect(postgres_port, "worker", password, "feature-late");
        run(feature.get(), "CREATE TABLE late_table (id TEXT PRIMARY KEY, v TEXT)");
        run(feature.get(), "INSERT INTO late_table VALUES ('x', 'late')");
        const auto diff = send(http::verb::get, control_port, base + "diff?left=main&right=feature-late");
        check(diff.status == 200 && diff.body.dump().find("late_table") != std::string::npos,
              "diff lists rows of a table created after the control workspace opened: " + diff.body.dump());
    }

    client.reset();  // the server stops only once its clients have left
    server.stop();
    control.stop();
    server_thread.join();
    control_thread.join();
    std::cout << "shared workspace concurrency tests passed\n";
    return 0;
}
