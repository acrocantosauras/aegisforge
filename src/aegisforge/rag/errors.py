"""Typed knowledge-retrieval errors.

An empty result list means "the search ran and found nothing".  Any failure to
run the search must be raised as one of these errors so that it can never be
mistaken for an empty (successful) retrieval.

    kind          meaning
    ------------  ----------------------------------------------------------
    unavailable   database/connection not reachable, or resources exhausted
    timeout       the query exceeded the statement/client timeout
    invalid_query invalid query/vector, missing extension or table, or a
                  missing tenant context (configuration/usage error)
    failed        any other retrieval failure
"""
from __future__ import annotations


class KnowledgeRetrievalError(Exception):
    kind = "failed"
    # Transient conditions may succeed on a later attempt; configuration or
    # query errors will not.  Callers must NOT add unbounded retries on top.
    transient = False

    def __init__(self, message: str = "", *, cause: BaseException | None = None) -> None:
        super().__init__(message or self.kind)
        self.__cause__ = cause


class KnowledgeUnavailableError(KnowledgeRetrievalError):
    kind = "unavailable"
    transient = True


class KnowledgeTimeoutError(KnowledgeRetrievalError):
    kind = "timeout"
    transient = True


class KnowledgeQueryError(KnowledgeRetrievalError):
    kind = "invalid_query"
    transient = False


def classify_db_error(exc: BaseException) -> KnowledgeRetrievalError:
    """Map a database/driver exception to a typed retrieval error."""
    if isinstance(exc, KnowledgeRetrievalError):
        return exc
    # _ensure_table() wraps the driver error in a RuntimeError; look through it.
    base: BaseException = exc.__cause__ if isinstance(exc, RuntimeError) and exc.__cause__ else exc
    orig = getattr(base, "orig", base)
    sqlstate = str(getattr(orig, "sqlstate", "") or getattr(orig, "pgcode", "") or "")
    text = f"{type(orig).__name__}: {orig}".lower()
    detail = f"{type(orig).__name__}"  # never include SQL text or parameters in messages

    if isinstance(base, TimeoutError) or sqlstate == "57014" or "statement timeout" in text:
        return KnowledgeTimeoutError(f"knowledge search timed out ({detail})", cause=exc)
    if sqlstate.startswith(("08", "53", "57P")) or any(
        marker in text
        for marker in ("connection refused", "could not connect", "connection is closed", "server closed the connection",
                       "connection timeout", "timeout expired", "no route to host", "name or service not known",
                       "operationalerror", "interfaceerror")
    ):
        return KnowledgeUnavailableError(f"knowledge store unavailable ({detail})", cause=exc)
    if sqlstate.startswith(("42", "22")) or any(
        marker in text
        for marker in ("type \"vector\" does not exist", "extension \"vector\"", "different vector dimensions",
                       "invalid input syntax for type vector", "undefinedfunction", "undefinedobject",
                       "undefinedtable", "dataerror")
    ):
        return KnowledgeQueryError(f"knowledge query invalid or store misconfigured ({detail})", cause=exc)
    return KnowledgeRetrievalError(f"knowledge search failed ({detail})", cause=exc)
