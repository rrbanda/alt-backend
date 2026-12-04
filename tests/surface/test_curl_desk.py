"""AR-000 / ENTRY-1: real curl, migrations, assertions, concurrent retries, no DB seeds."""
import asyncio
import base64
import json
import os
import secrets
import socket
import sys
import time
from hashlib import sha256
from pathlib import Path

import pytest
import yaml
from jose import jwt
from jsonschema import Draft202012Validator, FormatChecker


@pytest.mark.asyncio
async def test_curl_desk(engine,tmp_path):
    raw = Path("contracts/openapi.yaml").read_bytes()
    assert sha256(raw).hexdigest() == "e64faed8d53a753459ffc4bfde5f0403e6ddb50a2bcd8c214756f796cfdb8602"
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    signer=Ed25519PrivateKey.generate()
    pk=signer.public_key().public_bytes_raw().hex()
    spec = yaml.safe_load(raw)
    from datetime import date
    from sqlalchemy.ext.asyncio import async_sessionmaker
    secret = secrets.token_urlsafe(40)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        proc = await asyncio.create_subprocess_exec(sys.executable, "-m", "uvicorn", "app.main:app",
            "--fd", str(sock.fileno()), "--log-level", "error", pass_fds=(sock.fileno(),), env={
                **os.environ, "DATABASE_URL": engine.url.render_as_string(hide_password=False),
                "ENVIRONMENT": "test", "TRADING_MODE": "PAPER", "BOT_MODE": "DISABLED", "STRATEGY_GRANT_PUBLIC_KEY":pk,
                "OWNER_SUBJECT": "desk-test", "DESK_ASSERTION_SECRET": secret,
                "INSTALLATION_ID": "curl", "DESK_ISSUER": "fixture", "DESK_AUDIENCE": "fixture",
                "PEAD_SCAN_ARCHIVE":str(tmp_path),"ALT_MOM_SCAN_ARCHIVE":str(tmp_path),"PEAD_RESEARCH_ARCHIVE":str(tmp_path),"HERMES_API_URL":"",
                })
        now = int(time.time())
        token = jwt.encode(dict(sub="desk-test", scope="test:curl", mode="PAPER", iss="fixture",
                                aud="fixture", iat=now, exp=now+180), secret, algorithm="HS256")

        async def curl(path, schema, status=200, body=None, key=None,method=None):
            args = ["curl", "--disable", "--silent", "--show-error", "--noproxy", "*", "--max-time", "8",
                    "--config", "-", "-w", "\n%{http_code}", f"http://127.0.0.1:{port}/api/v1{path}"]
            if body is not None:
                args.extend(["--json", json.dumps(body)])
            if method:args.extend(["-X",method])
            if key:
                args.extend(["-H", f"Idempotency-Key: {key}"])
            sub = await asyncio.create_subprocess_exec(*args, stdin=-1, stdout=-1)
            stdout, _ = await sub.communicate(f'header = "Authorization: Bearer {token}"\n'.encode())
            payload, code = stdout.rsplit(b"\n", 1)
            assert int(code) == status, payload
            result = json.loads(payload)
            item = {"$ref": "#/components/schemas/"+schema} if isinstance(schema, str) else schema
            Draft202012Validator({"components": spec["components"], **item},
                                 format_checker=FormatChecker()).validate(result)
            return result
        try:
            async with asyncio.timeout(10):
                while True:
                    try:
                        _, w = await asyncio.open_connection("127.0.0.1", port)
                        w.close()
                        await w.wait_closed()
                        break
                    except OSError:
                        await asyncio.sleep(.03)
            assert (await curl("/accounts", "AccountPage"))["items"] == []
            body = dict(alias="Retirement", accountType="PLAN_401K", provider="Participant", method="MANUAL")
            a, b = await asyncio.gather(*[curl("/accounts", "Account", 201, body, "one") for _ in range(2)])
            assert a == b
            await curl("/accounts", "ApiError", 409, body | {"alias": "Different"}, "one")
            await curl("/accounts", "ApiError", 400, body)
            assert (await curl("/accounts", "AccountPage"))["items"] == [a]
            assert (await curl("/session", "Principal"))["accountIds"] == [a["accountId"]]
            await curl("/home", "Home")
            await curl("/diagnostics", "DiagnosticPage")
            await curl("/capabilities", "CapabilityPage")
            assert not (await curl("/capabilities?provider=unlisted", "CapabilityPage"))["items"]
            events = await curl("/activity?decisionId="+a["accountId"], "ActivityPage")
            assert len(events["items"]) == 1
            upload = dict(sourceType="STATEMENT", sourceDate="2026-01-01", filename="note.txt",
                          mediaType="text/plain", contentBase64="bm90ZQ==")
            path = "/accounts/"+a["accountId"]+"/evidence"
            doc = await curl(path, "EvidenceHandle", 201, upload, "doc")
            assert doc["digest"] == sha256(b"note").hexdigest()
            assert doc == await curl(path, "EvidenceHandle", 201, upload, "doc")
            statement = dict(observedDate="2026-01-01", timezone="America/New_York", currency="USD",
                             kind="FULL", cashTreatment="INCLUDED_IN_ROWS", controlTotalUsd="125.50",
                             rows=[dict(fundId="plan-A", units="1.5", valueUsd="125.50",
                                        assetClass="EQUITY", change="UPSERT")])
            encoded = base64.b64encode(json.dumps(statement | {
                "costBasisPerUnitUsd": {"plan-A": "75.00"}}).encode()).decode()
            source = await curl(path, "EvidenceHandle", 201, upload | dict(
                filename="source.json", mediaType="application/json", contentBase64=encoded), "json")
            terms = statement | dict(baseSnapshotId=None, sourceRef=source["evidenceRef"],
                                     sourceDigest=source["digest"])
            imports = f"/employer-plans/{a['accountId']}/imports"
            await curl(imports, "ApiError", 422, terms | {"controlTotalUsd": "50"}, "bad")
            preview = await curl(imports, "ImportPreview", 201, terms, "preview")
            confirm = f"/plan-imports/{preview['importId']}/confirm"
            await curl(confirm, "ApiError", 409, {"expectedRevision": 2}, "stale")
            snapshot = await curl(confirm, "Snapshot", 200, {"expectedRevision": 1}, "commit")
            assert snapshot["evidenceRefs"] == [source["evidenceRef"]]
            assert snapshot["accountId"] == a["accountId"]
            household = await curl("/household", "Household")
            assert household["accountSnapshots"] == [snapshot]
            mandate = dict(expectedRevision=0, accountIds=[a["accountId"]], goal="Retirement",
                           targetWeights={"EQUITY":"0.6","BOND":"0.4"}, cashReserveUsd="0",
                           taxableSalesPreference="AVOID")
            saved = await curl("/household/mandates", "Mandate", 201, mandate, "mandate")
            assert await curl("/household/mandate", "Mandate") == saved
            await curl("/household/mandates", "ApiError", 409, mandate, "different")
            menu = await curl(path, "EvidenceHandle", 201, upload | {"sourceType":"MENU"}, "menu")
            comparison = await curl(imports.replace("/imports","/comparisons"), "Comparison", 201,
                dict(snapshotId=snapshot["snapshotId"], menuEvidenceRef=menu["evidenceRef"],
                     assumptions=[], targetWeights=mandate["targetWeights"]), "compare")
            options = comparison["options"]
            assert [(o["option"],o["feasible"]) for o in options] == [("KEEP", True)]
            endpoint = "/plan-comparisons/"+comparison["comparisonId"]+"/select"
            await curl(endpoint, "ApiError", 409, {"expectedRevision":1,"option":"CORRECT_NOW"}, "reject")
            schema = spec["paths"]["/plan-comparisons/{id}/select"]["post"]["responses"]["201"]["content"]["application/json"]["schema"]
            decision = await curl(endpoint, schema, 201, {"expectedRevision":1,"option":"KEEP"}, "keep")
            receipt = await curl("/plan-decisions/"+decision["decisionId"]+"/receipt","PlanReceipt")
            assert receipt["exchangeStatus"]=="NOT_REQUESTED" and receipt["eligiblePayroll"] is None
            # H1/H3: use HTTP-enrolled IRA and taxable accounts, including confirmed
            # statements; the earlier unrelated 401(k) is outside this mandate.
            from datetime import datetime,UTC,timedelta
            today=datetime.now(UTC).date()
            async def brokerage(alias,typ):
                return (await curl("/accounts","Account",201,dict(alias=alias,accountType=typ,
                            provider="participant",method="MANUAL"),alias))["accountId"]
            ira=await brokerage("ira","IRA_ROTH")
            taxable=await brokerage("taxable","TAXABLE")
            async def confirm_statement(account,rows,when,key,base=None,planning=None):
                from decimal import Decimal
                terms=dict(baseSnapshotId=base,observedDate=when.isoformat(),timezone="UTC",currency="USD",
                           kind="FULL",cashTreatment="INCLUDED_IN_ROWS",
                           controlTotalUsd=str(sum(Decimal(v) for k,v in rows)),
                           rows=[dict(fundId=f"f{i}",units="1",valueUsd=v,assetClass=k,change="UPSERT")
                                 for i,(k,v) in enumerate(rows)])
                src=dict(terms,costBasisPerUnitUsd={r["fundId"]:"1" for r in terms["rows"]})
                if planning:src["iraPlanning"]=planning
                path=f"/accounts/{account}"
                doc=await curl(path+"/evidence","EvidenceHandle",201,dict(sourceType="STATEMENT",sourceDate=when.isoformat(),
                    filename="statement.json",mediaType="application/json",contentBase64=base64.b64encode(json.dumps(src).encode()).decode()),key)
                await asyncio.sleep(0.05)  # allow PostgreSQL to propagate evidence commit across connection pool
                p=await curl(path+"/imports","ImportPreview",201,terms|dict(sourceRef=doc["evidenceRef"],sourceDigest=doc["digest"]),key)
                return await curl(f"/plan-imports/{p['importId']}/confirm","Snapshot",200,{"expectedRevision":1},key)
            rows=[("EQUITY","315028"),("BOND","32781"),("CASH","17000")]
            await confirm_statement(ira,[("CASH","95000")],today-timedelta(days=1),"ira-s1",
                    planning=dict(availableCashUsd="95000",centDenominatedNoFeeFunds={"EQUITY":"E","BOND":"B"}))
            tax_snap=await confirm_statement(taxable,rows,today-timedelta(days=1),"tax-s1")
            m=await curl("/household/mandates","Mandate",201,mandate|dict(expectedRevision=1,accountIds=[ira,taxable],
                    targetWeights={"EQUITY":"0.70","BOND":"0.25","CASH":"0.05"}),"ira-mandate")
            async def propose(key):
                snapshot=await curl("/household","Household")
                request=dict(snapshotId=snapshot["snapshotId"],mandateId=m["mandateId"],mandateRevision=m["revision"])
                return await curl("/household/plans","WealthPlan",201,request,key),request
            plan,request=await propose("compare-ira")
            assert plan["feasible"] and plan["taxableSalesUsd"]=="0"
            assert [(l["accountId"],l["instrumentId"],l["valueUsd"]) for l in plan["legs"]]==[(ira,"E","6838.3"),(ira,"B","82171.25")]
            assert plan==await curl("/household/plans/"+plan["planId"],"WealthPlan")
            assert plan==await curl("/household/plans","WealthPlan",201,request,"compare-ira")
            ref=dict(kind="WEALTH_PLAN",resourceId=plan["planId"],revision=1)
            ctx_url=f"/decision-contexts/WEALTH_PLAN/{plan['planId']}?revision=1"
            ctx=await curl(ctx_url,"DecisionContext")
            assert ctx["outcome"]=="SCENARIO" and ctx["current"]
            resp=await curl("/decision-contexts/commentary","DecisionCommentary",200,
                            dict(context=ref,task="COMPARE_WITH_KEEP"),"ira-help")
            assert resp["status"]=="HERMES_UNAVAILABLE" and resp["context"]==ctx
            await confirm_statement(taxable,[("UNKNOWN","315028"),*rows[1:]],today,"tax-s2",tax_snap["snapshotId"])
            await curl("/household/plans","ApiError",409,request,"stale-compare")
            assert not (await curl(ctx_url,"DecisionContext"))["current"]
            blocked_plan,_=await propose("classify-ira")
            assert not blocked_plan["feasible"] and not blocked_plan["legs"] and blocked_plan["residualPp"] is None
            assert "UNCLASSIFIED_HOLDING" in blocked_plan["reasonCodes"]
            await curl(ctx_url.replace("revision=1","revision=2"),"ApiError",409)
            # The browser selects once. A separate worker process performs a due
            # scan with no HTTP callback, no web session and no broker credentials.
            VERSION="STRAT-001-PEAD.reference-v1"
            endpoint=f"/trading/accounts/{taxable}/strategy"
            change=dict(strategyVersion=VERSION,enabled=True,expectedRevision=0)
            retired=await curl(endpoint,"ApiError",409,change,"retired","PUT")
            assert retired["error"]=="STRATEGY_RETIRED"
            from app.services.session_scan import MOMENTUM
            change=dict(strategyVersion=MOMENTUM,enabled=True,expectedRevision=0)
            selected=await curl(endpoint,"AccountStrategy",200,change,"activate","PUT")
            assert selected==await curl(endpoint,"AccountStrategy",200,change,"activate","PUT")
            assert selected["canonicalGrant"] is None
            wenv={"PATH":os.environ["PATH"],"DATABASE_URL":engine.url.render_as_string(hide_password=False),
                  "ENVIRONMENT":"test","INSTALLATION_ID":"curl","TRADING_MODE":"PAPER","BOT_MODE":"DISABLED",
                  "OWNER_SUBJECT":"desk-test","PEAD_SCAN_ARCHIVE":str(tmp_path),"STRATEGY_MEMBERSHIP_FILE":"",
                  "STRATEGY_GRANT_PUBLIC_KEY":pk}
            for _ in range(2):
                process=await asyncio.create_subprocess_exec(sys.executable,"-m","app.strategy_worker","--once",env=wenv)
                assert await process.wait()==0
            readback=await curl(endpoint,"AccountStrategyStatus")
            assert readback["activation"]["strategyVersion"]==MOMENTUM
            await curl(endpoint,"ApiError",409,change|{"enabled":False},"bad-pause","PUT")
            paused=await curl(endpoint,"AccountStrategy",200,change|{"expectedRevision":1,"enabled":False},"pause","PUT")
            assert not paused["enabled"]
            from examples.decision_packets import household as household_packet
            # Trading controls — autonomous entry gate (enable/disable via DB)
            status=await curl("/controls/trading",dict(type="object"))
            assert status["tradingApproved"] is True  # no DB row = approved by default
            assert "grantActive" in status and "openPositions" in status and "config" in status
            # POST endpoints have no request body; pass method="POST" explicitly
            disabled=await curl("/controls/trading/disable",dict(type="object"),200,None,None,"POST")
            assert disabled["tradingApproved"] is False
            enabled=await curl("/controls/trading/enable",dict(type="object"),200,None,None,"POST")
            assert enabled["tradingApproved"] is True

            catalog=await curl("/strategies","StrategyPage")
            # Check ALT-MOM-01 is present; use membership check so a second registered
            # strategy doesn't break this assertion.
            assert any(s["strategyId"]=="ALT-MOM-01" for s in catalog["items"])
            # MONTH has no strategy; DAY has ALT-ORB-01 so it no longer returns empty
            for horizon in ("MONTH",):
                filtered=await curl("/strategies?holdingHorizon="+horizon,"StrategyPage")
                assert filtered==dict(items=[],nextCursor=None,requestedHorizon=horizon,discoveryStatus="NO_COMPATIBLE_STRATEGY")
            day_filtered=await curl("/strategies?holdingHorizon=DAY","StrategyPage")
            assert any(s["strategyId"]=="ALT-ORB-01" for s in day_filtered["items"])
            swing=await curl("/strategies?holdingHorizon=WEEK","StrategyPage")
            # WEEK only contains ALT-MOM-01; catalog has both MOM-01 and ORB-01
            assert any(s["strategyId"]=="ALT-MOM-01" for s in swing["items"])
            from tests.research.test_alt_mom import batch as momentum_batch
            mb=momentum_batch()
            mv=swing["items"][0]["version"]
            (tmp_path/f"{mb.session}.json").write_text(json.dumps(dict(evidenceClass="TEST_FIXTURE",universeComplete=True,batch=mb.model_dump(mode="json"))))
            mr=await curl("/trading/scans","Scan",202,dict(strategyVersion=mv,session=str(mb.session)),"momentum-scan")
            mw=await curl("/trading/watchlist?accountId="+a["accountId"]+"&scanId="+mr["scanId"],"Watchlist")
            assert [i["symbol"] for i in mw["items"]]==["AA","ZZ"]
            assert mw["items"][0]["evidence"]["strategyVersion"]==mv
            for legacy in (VERSION,"STRAT-002-SEC-EPS-YOY.basic-iex-v1","STRAT-003-ORB.iex-v2"):
                await curl("/trading/scans","ApiError",404,dict(strategyVersion=legacy,session=str(mb.session)),"retire-"+legacy)
            await curl("/strategies/STRAT-003-ORB/intraday","ApiError",404)
            await curl("/strategies?holdingHorizon=INVALID","ApiError",400)
            endpoint="/research/decision-replays"
            schema="ReplayDecision"
            for i,packet in enumerate([household_packet()]):
                key=f"replay-{i}"
                r=await curl(endpoint,schema,201,packet,key)
                assert r["executionAuthority"]=="NONE"
                if i:
                    assert r["result"]["units"]==[49,20][i-1]
                else:
                    assert r["result"]["fundingCashAfterUsd"]=="5990.45"
                assert r==await curl(endpoint,schema,201,packet,key)
                await curl(endpoint,"ApiError",409,packet|{"asOf":"2026-05-06T21:00:00Z"},key)
                resource=f"{endpoint}/{r['decisionId']}"
                assert (await curl(resource,"ReplayStored"))["result"]==r["result"]
                assert (await curl(resource+"/verification","ReplayVerification"))["matches"]
                explanation=await curl(resource+"/explanation","ReplayExplanation")
                assert set(explanation)=={"evidenceKind","policyVersion","outcome","reasonCodes",
                                          "binding","conditions","executionAuthority"}
                assert explanation["outcome"]==r["result"]["outcome"]
            # Household replay explanations and linked chat history remain available.
            did=r["decisionId"]
            source=f"/research/decision-replays/{did}/explanation"
            events=await curl("/activity?decisionId="+did,"ActivityPage")
            assert [(e["kind"],e["resourceId"]) for e in events["items"]]==[("RESEARCH_REPLAY",did)]
            t=await curl("/threads","Thread",201,{"title":"Explain this plan","decisionId":did},"explain")
            answer=await curl("/threads/"+t["threadId"]+"/messages","Message",200,{"expectedRevision":t["revision"],"text":"Explain this decision"},"explain-plan")
            assert answer["citations"]==["/api/v1"+source]
        finally:
            proc.terminate()
            await proc.wait()
