# app/llm.py
import json
import logging
import os
import re
import time
from typing import Optional, Tuple

from sqlalchemy import text
from sqlmodel import Session

try:
    # openai>=1.0 client-based SDK
    from openai import OpenAI
    from openai import APIError, APITimeoutError, RateLimitError, APIConnectionError
except Exception:  # pragma: no cover - import guard for environments without openai
    OpenAI = None  # type: ignore

    class APIError(Exception):
        pass

    class APITimeoutError(APIError):
        pass

    class RateLimitError(APIError):
        pass

    class APIConnectionError(APIError):
        pass


# --------------------------------------------------------------------------- #
# Errors – the caller maps these to HTTP status codes.
# --------------------------------------------------------------------------- #
class ProviderUnavailable(Exception):
    """The LLM provider failed (timeout, rate limit, connection, no key) -> HTTP 503."""


class BadQuery(Exception):
    """The question could not be turned into a safe, runnable SELECT -> HTTP 400."""


# --------------------------------------------------------------------------- #
# Prompt engineering – keep these at module level so they are easy to tweak.
# --------------------------------------------------------------------------- #
SYSTEM_PROMPT = """
You are a financial analyst assistant. The user will ask questions about a company's
financial data that lives in a relational table called `financial_records`. The
schema is:

id INTEGER PK,
dataset_id TEXT,
period_start DATE,
period_end DATE,
metric TEXT,
amount REAL,
currency TEXT,
category TEXT,
sub_category TEXT

Write a **single** read-only ANSI-SQL SELECT query that returns the exact rows
needed to answer the question. Do NOT use any column that does not exist. Never
write INSERT, UPDATE, DELETE, DROP or any statement that changes data. Do NOT add
LIMIT unless the question explicitly asks for it. Return ONLY the SQL statement,
wrapped in a ```sql ... ``` code block. If the request cannot be satisfied with the
data, return `SELECT NULL;` inside the code block and explain in plain language
below it.
"""

USER_PROMPT_TEMPLATE = """User question: {question}

{extra_context}"""

ANSWER_PROMPT = """Based on the result of the previous SQL query, write a concise (1-2 sentences) natural-language answer. Include the most important numbers and, if helpful, mention the rows that contributed to the answer.

If you need to perform additional calculations (e.g. percentages), you may do them in your answer - do NOT issue a second SQL query.

Answer: """

# Capture the SQL inside a ```sql ... ``` fence; fall back to a bare fenced block.
SQL_REGEX = r"```(?:sql)?\s*(.*?)\s*```"

# Statements that must never reach the database from a generated query.
_FORBIDDEN = re.compile(
    r"\b(INSERT|UPDATE|DELETE|DROP|ALTER|CREATE|REPLACE|TRUNCATE|ATTACH|DETACH|"
    r"PRAGMA|GRANT|REVOKE|VACUUM|REINDEX|MERGE)\b",
    re.IGNORECASE,
)


def _ensure_read_only(sql: str) -> str:
    """Allow exactly one read-only SELECT/CTE statement. Raise BadQuery otherwise.

    This is the guardrail that stops an LLM-generated (or prompt-injected) query
    from mutating the financial store.
    """
    cleaned = sql.strip().rstrip(";").strip()
    if not cleaned:
        raise BadQuery("empty SQL statement")
    # Reject multiple statements (anything after a semicolon separator).
    if ";" in cleaned:
        raise BadQuery("only a single SQL statement is allowed")
    if not re.match(r"(?is)^\s*(SELECT|WITH)\b", cleaned):
        raise BadQuery("only read-only SELECT queries are allowed")
    if _FORBIDDEN.search(cleaned):
        raise BadQuery("data-modifying SQL is not allowed")
    return cleaned


class NLQueryEngine:
    """Encapsulates the two-step NL-to-SQL -> answer flow."""

    def __init__(self, api_key: Optional[str]):
        self.logger = logging.getLogger("NLQueryEngine")
        if not api_key:
            # Fail closed: without a key there is no reasoning model to call.
            raise ProviderUnavailable("OPENAI_API_KEY is not set")
        if OpenAI is None:
            raise ProviderUnavailable("the `openai` package (>=1.0) is not installed")
        self.model = os.getenv("OPENAI_MODEL", "gpt-4o-mini")
        self.timeout_s = float(os.getenv("OPENAI_TIMEOUT_S", "30"))
        self.max_retries = int(os.getenv("OPENAI_MAX_RETRIES", "2"))
        self.client = OpenAI(api_key=api_key, timeout=self.timeout_s)

    # --------------------------------------------------------------------- #
    # LLM call with a bounded timeout and retry/backoff on transient errors.
    # --------------------------------------------------------------------- #
    async def _call_llm(self, messages) -> str:
        last_exc: Optional[Exception] = None
        for attempt in range(self.max_retries + 1):
            try:
                response = self.client.chat.completions.create(
                    model=self.model,
                    messages=messages,
                    temperature=0.0,
                )
                return response.choices[0].message.content or ""
            except (APITimeoutError, RateLimitError, APIConnectionError) as exc:
                last_exc = exc
                if attempt < self.max_retries:
                    backoff = 0.5 * (2 ** attempt)
                    self.logger.warning(
                        "LLM call failed (%s), retry %d/%d in %.1fs",
                        type(exc).__name__, attempt + 1, self.max_retries, backoff,
                    )
                    time.sleep(backoff)
                    continue
            except APIError as exc:
                # Non-transient API error: do not retry.
                self.logger.exception("LLM API error")
                raise ProviderUnavailable(f"LLM provider error: {type(exc).__name__}") from exc
            except Exception as exc:  # pragma: no cover - defensive
                self.logger.exception("Unexpected LLM failure")
                raise ProviderUnavailable("unexpected LLM failure") from exc
        raise ProviderUnavailable(
            f"LLM provider unavailable after {self.max_retries + 1} attempts"
        ) from last_exc

    async def answer(
        self,
        question: str,
        db_session: Session,
        extra_context: Optional[str] = None,
    ) -> Tuple[str, str]:
        """
        1. Build the prompt and ask the model for a SQL statement.
        2. Extract the SQL with a regex and enforce read-only.
        3. Run the SQL against the DB.
        4. Feed the result set back to the model and ask for a short narrative.
        Returns: (sql_text, narrative_answer)
        """
        # ----------------------------------------------- 1. Build prompt
        user_msg = USER_PROMPT_TEMPLATE.format(
            question=question, extra_context=extra_context or ""
        )
        messages = [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": user_msg},
        ]
        sql_response = await self._call_llm(messages)
        self.logger.debug("LLM raw SQL response: %s", sql_response)

        # ----------------------------------------------- 2. Extract + guard SQL
        match = re.search(SQL_REGEX, sql_response, re.DOTALL | re.IGNORECASE)
        raw_sql = match.group(1) if match else sql_response
        sql = _ensure_read_only(raw_sql)
        self.logger.info("Generated SQL: %s", sql)

        # ----------------------------------------------- 3. Run SQL (read-only)
        try:
            rows = db_session.exec(text(sql)).fetchall()
            data_for_prompt = json.dumps(
                [dict(r._mapping) for r in rows], indent=2, default=str
            )
        except BadQuery:
            raise
        except Exception as exc:
            self.logger.exception("SQL execution failed")
            raise BadQuery(f"generated SQL could not be executed: {exc}") from exc

        # ----------------------------------------------- 4. Narrative
        answer_msg = (
            ANSWER_PROMPT
            + "\n\nResult set:\n```json\n"
            + data_for_prompt
            + "\n```"
        )
        answer = await self._call_llm(
            [
                {"role": "system", "content": "You are a concise financial analyst."},
                {"role": "user", "content": answer_msg},
            ]
        )
        return sql, answer.strip()
