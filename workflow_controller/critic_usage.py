"""Readable provider token accounting; creating the view never makes a model request."""
from __future__ import annotations

import argparse
from contextlib import closing
from pathlib import Path
import sqlite3

from .state import encode, run_lock

# A dated provider-documentation snapshot for an exact returned model, not an alias.
# Unknown returned models deliberately have no denominator. Do not update historical
# entries implicitly when an alias is repointed or the catalog changes.
CONTEXT_LIMIT = (
    "https://ellm.nrp-nautilus.io/v1", "Qwen/Qwen3.8-27B", 1_000_000,
    "provider_documentation", "https://nrp.ai/documentation/userdocs/ai/llm-managed/models/",
    "2026-10-12",
)


def ensure_schema(db):
    db.executescript("""
        CREATE TABLE IF NOT EXISTS critic_model_context_limits (
            base_url TEXT NOT NULL, response_model TEXT NOT NULL,
            context_window_tokens INTEGER NOT NULL CHECK(context_window_tokens > 0),
            limit_basis TEXT NOT NULL, source_url TEXT NOT NULL, verified_on TEXT NOT NULL,
            PRIMARY KEY(base_url,response_model));
        CREATE VIEW IF NOT EXISTS critic_token_usage AS
        WITH tokens AS (
            SELECT c.report_id,c.evaluation_id,c.status,c.created_at,
                json_extract(c.request,'$.request.model') AS requested_model,
                json_extract(c.response,'$.raw.model') AS response_model,
                rtrim(json_extract(c.request,'$.base_url'),'/') AS base_url,
                json_extract(c.request,'$.context_id') AS context_id,
                CASE WHEN json_type(c.request,'$.request.max_tokens')='integer'
                    AND json_extract(c.request,'$.request.max_tokens') >= 0
                    THEN json_extract(c.request,'$.request.max_tokens') END AS max_output_tokens,
                CASE WHEN json_type(c.response,'$.raw.usage.prompt_tokens')='integer'
                    AND json_extract(c.response,'$.raw.usage.prompt_tokens') >= 0
                    THEN json_extract(c.response,'$.raw.usage.prompt_tokens') END AS input_tokens,
                CASE WHEN json_type(c.response,'$.raw.usage.completion_tokens')='integer'
                    AND json_extract(c.response,'$.raw.usage.completion_tokens') >= 0
                    THEN json_extract(c.response,'$.raw.usage.completion_tokens') END AS output_tokens,
                CASE WHEN json_type(c.response,'$.raw.usage.total_tokens')='integer'
                    AND json_extract(c.response,'$.raw.usage.total_tokens') >= 0
                    THEN json_extract(c.response,'$.raw.usage.total_tokens') END AS total_tokens
            FROM critic_reports c
        )
        SELECT e.round_id,t.status,
            t.input_tokens,l.context_window_tokens,
            ROUND(100.0*t.input_tokens/l.context_window_tokens,4) AS input_context_pct,
            t.output_tokens,t.total_tokens,
            ROUND(100.0*t.total_tokens/l.context_window_tokens,4) AS total_context_pct,
            t.response_model,t.requested_model,
            1.0*t.input_tokens/l.context_window_tokens AS input_context_ratio,
            1.0*t.total_tokens/l.context_window_tokens AS total_context_ratio,
            t.max_output_tokens,t.context_id,
            CASE WHEN t.input_tokens IS NOT NULL AND t.output_tokens IS NOT NULL AND t.total_tokens IS NOT NULL
                THEN 'provider_reported' WHEN t.input_tokens IS NOT NULL OR t.output_tokens IS NOT NULL OR t.total_tokens IS NOT NULL
                THEN 'partial_provider_usage' ELSE 'unavailable' END AS usage_status,
            l.limit_basis,l.source_url AS context_limit_source,l.verified_on AS context_limit_verified_on,
            t.report_id,t.evaluation_id,t.created_at
        FROM tokens t LEFT JOIN round_evaluations e USING(evaluation_id)
            LEFT JOIN critic_model_context_limits l ON l.base_url=t.base_url AND l.response_model=t.response_model;
    """)
    with db:
        db.execute("INSERT OR IGNORE INTO critic_model_context_limits VALUES (?,?,?,?,?,?)", CONTEXT_LIMIT)


def main():
    parser = argparse.ArgumentParser(description="Add readable Critic token usage to an existing database; no API calls")
    parser.add_argument("--database", required=True)
    args = parser.parse_args()
    path = Path(args.database).resolve()
    if not path.is_file():
        parser.error("Database must already exist")
    with run_lock(path.parent), closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True)) as db:
        for name in ("critic_reports", "round_evaluations"):
            if not db.execute("SELECT 1 FROM sqlite_master WHERE name=? AND type='table'", (name,)).fetchone():
                parser.error("Database has no saved Critic schema")
        ensure_schema(db)
        cursor = db.execute("""SELECT round_id,status,input_tokens,context_window_tokens,input_context_pct,
            output_tokens,total_tokens,total_context_pct,usage_status FROM critic_token_usage ORDER BY created_at,report_id""")
        print(encode([dict(zip([d[0] for d in cursor.description], row)) for row in cursor]))


if __name__ == "__main__":
    main()
