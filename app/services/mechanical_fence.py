"""Ordered Postgres locks shared by mechanical parent, cancel and exit writers."""

from uuid import UUID

from sqlalchemy import text


async def fence(connection, scope, native, asset, *, session=False):
    # First key is also the emergency-stop interlock. Always take the same
    # order, including when the two writers manage different trial tickets.
    keys = ("pv-submit:" + scope, f"pv-exit:{UUID(native)}:{UUID(asset)}")
    stmt = text(
        "select pg_advisory_lock(hashtextextended(:key,0))"
        if session
        else "select pg_advisory_xact_lock(hashtextextended(:key,0))"
    )
    for key in keys:
        await connection.execute(stmt, {"key": key})
    # Session locks span the final independent read and bounded transport.
    # The caller invalidates the physical connection, also on cancellation.
    if session:
        await connection.commit()
