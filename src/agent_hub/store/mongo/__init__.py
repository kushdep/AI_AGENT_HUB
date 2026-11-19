"""MongoDB storage backend (selected with ``HUB_STORE_BACKEND=mongo``).

Mirrors the Postgres repositories in ``agent_hub.store`` method for method. Tenant isolation, which
Postgres enforces with row-level security, is enforced here by ``ScopedCollection``: repositories never
touch a raw collection, and every read, write and delete is bound to the transaction's tenant.
"""
