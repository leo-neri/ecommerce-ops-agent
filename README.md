# E-commerce Ops Agent

An AI agent that does the morning catalog review of an online store: it finds
pricing, promotion and stock problems with SQL, proposes fixes, and assigns
follow-ups. **It never changes the catalog on its own.** Every price change or
promotion it wants to end waits for a person to approve it.

Built with Python, SQLite and Claude (Anthropic API, tool use).

## The problem

Category managers in e-commerce lose the first hour of the day to the same
checks: a promotion running on a product that is out of stock, a discount that
sells below cost, a price that drifted far above competitors, a best-seller about
to run out, a supplier task nobody closed. Each is a simple query; the slow part
is reading the results, deciding what to do, and chasing the right person.

This agent does that part, and keeps a human on every decision that touches money.

## How it works

```mermaid
flowchart LR
    A[run_checks<br/>5 SQL checks] --> B{Claude}
    B -->|needs context| C[query_sql<br/>read-only]
    C --> B
    B -->|fix| D[propose_price_change<br/>propose_end_promotion]
    B -->|task for a person| E[create_followup]
    D --> F[(change_requests<br/>pending)]
    F --> G[Human review<br/>approve / reject]
    G -->|approved| H[(catalog)]
    B --> I[Daily report<br/>stdout + optional Slack]
```

| Tool | What it does | Can it change the catalog? |
|---|---|---|
| `run_checks` | Runs the five SQL checks in `ops_agent/checks.py` | No |
| `query_sql` | Any single `SELECT`, on a read-only connection | No |
| `propose_price_change` | Files a price change; refuses prices below the margin floor | No, only proposes |
| `propose_end_promotion` | Files a request to end a promotion | No, only proposes |
| `create_followup` | Assigns a dated task to the product owner | Writes a task, not the catalog |

Approval (`ops_agent.tools.decide_change`) is **not** a tool. The model has no
way to call it.

### Guardrails

- Detection is deterministic SQL, so the same data always gives the same findings.
- `query_sql` accepts one `SELECT`/`WITH` statement, and the connection is opened
  with SQLite `mode=ro` + `query_only`, so a write hidden in a CTE still fails (tested).
- A proposed price under the minimum margin is rejected with the minimum valid
  price, so the model can correct itself.
- Tools use strict schemas. A response whose arguments fail the schema is thrown
  away without running any of its tool calls.
- Tool errors go back to the model as `is_error` results instead of crashing the run.
- Every tool call is logged and returned in `RunResult.tool_calls` for audit.

### Model setup

`claude-opus-5-6` with adaptive thinking, `effort` set explicitly (default
`medium`, `--effort` to change), and server-side fallbacks enabled
(`fallbacks="default"`), so a declined request is retried on a fallback model.
The loop is written by hand instead of using a hosted agent because the
approval step and the audit log must live outside the model's reach. Claude Opus
5.6 needs 30-day data retention on the API account.

## Run it

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt

python -m ops_agent.cli seed      # demo.db with a fake grocery catalog
python -m ops_agent.cli checks    # the SQL findings, no model involved
```

To run the agent you need Anthropic API access:

```bash
ant auth login   # or set ANTHROPIC_API_KEY, ant CLI: https://platform.claude.com/docs/en/cli-sdks-libraries/cli/quickstart
python -m ops_agent.cli run       # the agent reviews the catalog and files proposals
python -m ops_agent.cli review    # you approve or reject each proposal
```

Set `SLACK_WEBHOOK_URL` to also post the report to a channel.

## Demo data

`ops_agent/db.py` builds a reproducible fake catalog of 22 grocery products,
four category managers, three competitors, 28 days of sales and a few planted
problems (promotion on an empty shelf, a 35% discount on a low-margin item, a
price 38% above the market, a product with less than a day of stock, an overdue
supplier task). All data is synthetic.

## Tests

```bash
pytest -q
```

The tests run offline. The model is replaced by a scripted client, which checks
that the loop runs every tool, returns all results in one message matched by
`tool_use_id`, feeds errors back to the model, and runs nothing when schema
enforcement fails. Other tests cover the SQL checks, the read-only guard, the
margin floor and the approval step.

## Project layout

```
ops_agent/
  db.py       schema and synthetic data
  checks.py   the five SQL checks
  tools.py    tool schemas, tool execution, human approval
  agent.py    the Messages API tool-use loop
  cli.py      seed / checks / run / review
tests/
```

## License

MIT
