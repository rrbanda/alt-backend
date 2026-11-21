"""Same stored interval and immutable receipt across 0045/0046."""

from alembic import command
from alembic.config import Config
import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from tests.tickets.test_paper_auto_once import original  # noqa: F401


async def test_existing_term_roundtrip(original, engine):  # noqa: F811
    _, _, manifest, native, _ = original

    def migrate(cx, fn, rev):
        cfg = Config("alembic.ini")
        cfg.attributes["connection"] = cx
        fn(cfg, rev)

    async with engine.begin() as cx:
        await cx.run_sync(migrate, command.upgrade, "0045")
        await cx.execute(
            text("insert into standing_sleeves values('paper:fixture',:d,:n,'{}')"),
            dict(d=manifest["desk"], n=native),
        )
        await cx.execute(
            text("""insert into standing_grants
            select 'historical',scope,desk,native,0,now(),now()+interval '168 hours','{}',null
            from standing_sleeves""")
        )
        query = text("select id,issued,expires,policy,disabled_at,generation from standing_grants")
        before = (await cx.execute(query)).one()
        for fn, rev in (
            (command.upgrade, "0046"),
            (command.downgrade, "0045"),
            (command.upgrade, "0046"),
        ):
            await cx.run_sync(migrate, fn, rev)
            assert (await cx.execute(query)).one() == before
        assert await cx.scalar(text("select term from standing_grants")) == "SEVEN_DAYS"
        for term in ("SEVEN_DAYS", "OWNER_CLI_UNTIL_DISABLED", "UNSPECIFIED"):
            with pytest.raises(IntegrityError, match="ck_standing_duration"):
                async with cx.begin_nested():
                    await cx.execute(
                        text("""insert into standing_grants
                        select 'invalid',scope,desk,native,0,issued+interval '1 minute',
                               null,policy,null,:term from standing_grants"""),
                        dict(term=term),
                    )
