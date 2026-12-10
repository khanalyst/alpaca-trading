"""The analyst service: the LLM side of the book.

Trust zone: this package holds the LLM key and no broker credentials.  Its
only inputs are the outbox packets the trader writes; its only outputs are
files in its own directory and operator notifications.  Nothing in the trader
reads anything written here, so the analyst cannot place, change or block an
order.  Every model call goes through ``gateway.LLMGateway`` and is recorded
in the append-only, hash-chained audit log (``audit.AuditLog``).
"""
