"""Tests run offline: the model is replaced by a scripted fake client."""

from datetime import date
from types import SimpleNamespace as NS

import pytest

from ops_agent import agent, checks, db, tools

TODAY = date(2026, 12, 22)


@pytest.fixture
def db_path(tmp_path):
    path = tmp_path / "test.db"
    db.seed(path, today=TODAY)
    return path


def ctx(path):
    return tools.ToolContext(db_path=path, today=TODAY)


def test_checks_find_every_planted_problem(db_path):
    with db.connect(db_path, read_only=True) as conn:
        found = checks.run_all(conn, TODAY)
    assert [r["sku"] for r in found["promo_without_stock"]] == ["SKU-004"]
    assert "SKU-010" in [r["sku"] for r in found["margin_below_floor"]]
    assert "SKU-015" in [r["sku"] for r in found["price_above_market"]]
    assert "SKU-007" in [r["sku"] for r in found["low_stock_cover"]]
    assert found["overdue_followups"][0]["days_late"] == 2


@pytest.mark.parametrize("sql", [
    "DELETE FROM products",
    "SELECT 1; DROP TABLE products",
    "UPDATE products SET price = 0",
    "",
])
def test_query_sql_rejects_writes(db_path, sql):
    with pytest.raises(tools.ToolError):
        tools.execute("query_sql", {"sql": sql}, ctx(db_path))


def test_read_only_connection_blocks_writes_that_slip_through(db_path):
    # A CTE can wrap a write in SQLite; the read-only connection still stops it.
    sql = "WITH x AS (SELECT 1) INSERT INTO followups (owner, task, due_on) SELECT 'a','b','2030-01-01'"
    with pytest.raises(tools.ToolError):
        tools.execute("query_sql", {"sql": sql}, ctx(db_path))


def test_price_change_below_margin_floor_is_rejected(db_path):
    with pytest.raises(tools.ToolError, match="below the 15% floor"):
        tools.execute("propose_price_change",
                      {"sku": "SKU-015", "new_price": 24.0, "reason": "match market"}, ctx(db_path))


def test_proposal_changes_nothing_until_approved(db_path):
    out = tools.execute("propose_price_change",
                        {"sku": "SKU-015", "new_price": 36.9, "reason": "6% above lowest competitor"},
                        ctx(db_path))
    price = lambda: db.connect(db_path).execute(
        "SELECT price FROM products WHERE sku='SKU-015'").fetchone()[0]
    before = price()
    assert before != 36.9
    tools.decide_change(db_path, out["change_request_id"], approve=True, by="tester")
    assert price() == 36.9


def test_rejected_proposal_leaves_catalog_alone(db_path):
    out = tools.execute("propose_end_promotion", {"promotion_id": 3, "reason": "no stock"}, ctx(db_path))
    tools.decide_change(db_path, out["change_request_id"], approve=False, by="tester")
    active = db.connect(db_path).execute("SELECT active FROM promotions WHERE id=3").fetchone()[0]
    assert active == 1


def test_followup_in_the_past_is_rejected(db_path):
    with pytest.raises(tools.ToolError):
        tools.execute("create_followup", {"owner": "ana", "sku": "SKU-004",
                                          "task": "restock", "due_on": "2020-01-01"}, ctx(db_path))


# --- agent loop with a scripted model ---------------------------------------

def tool_use(id_, name, input_):
    return NS(type="tool_use", id=id_, name=name, input=input_,
              model_dump=lambda **_: {"type": "tool_use", "id": id_, "name": name, "input": input_})


def text(t):
    return NS(type="text", text=t, model_dump=lambda **_: {"type": "text", "text": t})


class FakeClient:
    def __init__(self, responses):
        self.responses = list(responses)
        self.requests = []

    def create(self, **kwargs):
        # Copy the history: the loop keeps appending to the same list.
        self.requests.append({**kwargs, "messages": list(kwargs["messages"])})
        return self.responses.pop(0)


def test_agent_loop_runs_tools_and_returns_report(db_path):
    client = FakeClient([
        NS(stop_reason="tool_use", content=[tool_use("t1", "run_checks", {})]),
        NS(stop_reason="tool_use", content=[
            tool_use("t2", "propose_end_promotion", {"promotion_id": 3, "reason": "stock is 0"}),
            tool_use("t3", "query_sql", {"sql": "DELETE FROM products"}),
        ]),
        NS(stop_reason="end_turn", content=[text("1 promotion to end.")]),
    ])
    result = agent.run(db_path, client, today=TODAY)

    assert result.report == "1 promotion to end."
    assert [c["tool"] for c in result.tool_calls] == ["run_checks", "propose_end_promotion", "query_sql"]
    assert result.tool_calls[-1]["is_error"] is True
    assert len(tools.pending_changes(db_path)) == 1

    # Both tool results go back in one user message, matched by id.
    last = client.requests[-1]["messages"][-1]
    assert [r["tool_use_id"] for r in last["content"]] == ["t2", "t3"]
    assert last["content"][1]["is_error"] is True

    req = client.requests[0]
    assert req["model"] == "claude-opus-5-6"
    assert req["thinking"] == {"type": "adaptive"}
    assert req["fallbacks"] == "default"


def test_schema_failure_runs_no_tools_and_retries(db_path):
    client = FakeClient([
        NS(stop_reason="schema_enforcement_failed",
           content=[tool_use("bad", "propose_end_promotion", {"promotion_id": 3})]),
        NS(stop_reason="end_turn", content=[text("done")]),
    ])
    result = agent.run(db_path, client, today=TODAY)
    assert result.tool_calls == []
    assert tools.pending_changes(db_path) == []
