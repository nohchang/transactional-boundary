"""Transaction boundaries for SQLAlchemy's ``AsyncSession``.

Exactly two names live here — ``transactional`` (REQUIRED) and
``independent_transaction`` (REQUIRES_NEW), the same pair the synchronous
package exports. ``install_boundary_guard``, ``mark_read_only_entrypoint`` and
``configure`` stay at the package root and serve both worlds instead of being
duplicated here: the guard attaches itself to an AsyncSession's underlying
Session, and the other two only read or write ``session.info``, which the two
objects share. Keeping those three single-sourced is what preserves the "two
decorators x one flag" vocabulary inside each world instead of doubling it.
"""

from ._core import independent_transaction, transactional

__all__ = ["independent_transaction", "transactional"]
