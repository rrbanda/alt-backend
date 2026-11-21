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
    assert sha256(raw).hexdigest() == "4de488d0f4c8c27885dcf26cfe0b087758c5602dc21a59af906bdae53f60ce40"
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    signer=Ed25519PrivateKey.generate()
    pk=signer.public_key().public_bytes_raw().hex()
    spec = yaml.safe_load(raw)
    from datetime import date
    from sqlalchemy.ext.asyncio import async_sessionmaker
    from app.services.sec_feed import publish
    async with async_sessionmaker(engine).begin() as feed_db:
        await publish(feed_db,"test:curl","PAPER",date(2025,5,2),"offline-sec-fixture",
                      Path("examples/data/sec-yoy/2025-05-02.json").read_bytes())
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
            from app.services.activations import slot
            from app.services.session_scan import VERSION
            due,_=slot(datetime.now(UTC),VERSION)
            (tmp_path/f"{due.isoformat()}.json").write_text(json.dumps(dict(source="offline",
                evidenceClass="TEST_FIXTURE",session=due.isoformat(),universeComplete=True,events=[])))
            endpoint=f"/trading/accounts/{taxable}/strategy"
            change=dict(strategyVersion=VERSION,enabled=True,expectedRevision=0,requestedLimits={
                "maxOrderUsd":"500","maxExposureUsd":"900","maxTotalUsd":"900","maxOrders":1,
                "expiresAt":(datetime.now(UTC)+timedelta(hours=1)).isoformat(),"protectionPolicy":"POST_FILL_GTC_V1"})
            selected=await curl(endpoint,"AccountStrategy",200,change,"activate","PUT")
            assert selected==await curl(endpoint,"AccountStrategy",200,change,"activate","PUT")
            terms=json.loads(selected["canonicalGrant"])
            assert terms["coverageGap"]=="UNPROTECTED_UNTIL_STOP_WORKING" and terms["accountId"]==taxable
            signature=signer.sign(selected["canonicalGrant"].encode()).hex()
            approved=await curl(endpoint+"/grant","AccountStrategy",200,
                {"revision":selected["revision"],"signatureHex":signature},"signed")
            assert approved["executionStatus"]=="QUALIFICATION_REQUIRED"
            wenv={"PATH":os.environ["PATH"],"DATABASE_URL":engine.url.render_as_string(hide_password=False),
                  "ENVIRONMENT":"test","INSTALLATION_ID":"curl","TRADING_MODE":"PAPER","BOT_MODE":"DISABLED",
                  "OWNER_SUBJECT":"desk-test","PEAD_SCAN_ARCHIVE":str(tmp_path),"STRATEGY_MEMBERSHIP_FILE":"",
                  "STRATEGY_GRANT_PUBLIC_KEY":pk}
            for _ in range(2):
                process=await asyncio.create_subprocess_exec(sys.executable,"-m","app.strategy_worker","--once",env=wenv)
                assert await process.wait()==0
            readback=await curl(endpoint,"AccountStrategyStatus")
            assert len(readback["runs"])==1 and readback["runs"][0]["matched"]==0
            assert (await curl("/trading/watchlist?accountId="+taxable,"Watchlist"))["scanStatus"]=="COMPLETE"
            await curl(endpoint,"ApiError",409,change|{"enabled":False},"bad-pause","PUT")
            paused=await curl(endpoint,"AccountStrategy",200,change|{"expectedRevision":1,"enabled":False},"pause","PUT")
            assert not paused["enabled"]
            from examples.decision_packets import household as household_packet, trading
            catalog=await curl("/strategies","StrategyPage")
            for horizon in ("MONTH",):
                filtered=await curl("/strategies?holdingHorizon="+horizon,"StrategyPage")
                assert filtered==dict(items=[],nextCursor=None,requestedHorizon=horizon,discoveryStatus="NO_COMPATIBLE_STRATEGY")
            swing=await curl("/strategies?holdingHorizon=WEEK","StrategyPage")
            assert len(swing["items"])==4 and swing["items"][0]["strategyId"]=="ALT-MOM-01"
            from tests.research.test_alt_mom import batch as momentum_batch
            mb=momentum_batch()
            mv=swing["items"][0]["version"]
            (tmp_path/f"{mb.session}.json").write_text(json.dumps(dict(evidenceClass="TEST_FIXTURE",universeComplete=True,batch=mb.model_dump(mode="json"))))
            mr=await curl("/trading/scans","Scan",202,dict(strategyVersion=mv,session=str(mb.session)),"momentum-scan")
            mw=await curl("/trading/watchlist?accountId="+a["accountId"]+"&scanId="+mr["scanId"],"Watchlist")
            assert [i["symbol"] for i in mw["items"]]==["AA","ZZ"]
            assert mw["items"][0]["evidence"]["strategyVersion"]==mv
            day_list=await curl("/strategies?holdingHorizon=DAY","StrategyPage")
            assert [s["version"] for s in day_list["items"]]==["STRAT-003-ORB.iex-v2","STRAT-003-ORB.iex-event-v1"]
            from app.services.day_universe import DayUniverse,VERSION as ORB_VERSION
            replay_path="/strategies/STRAT-003-ORB/intraday?asOf="
            assert (await curl(replay_path+"2026-11-19T09:40:00-05:00","ApiError",409))["error"]=="NO_POINT_IN_TIME_DAY_UNIVERSE"
            async with async_sessionmaker(engine).begin() as db:
                stamp=datetime.fromisoformat("2026-11-19T09:35:00-05:00")
                db.add(DayUniverse(id="a"*64,scope="test:curl",version=ORB_VERSION,day=stamp.date(),
                    captured=stamp,observed=stamp,source_count=2,members=[{"symbol":"TESTA","volume":123,"assetId":"fixture"}]))
            assert (await curl(replay_path+"2026-11-19T09:34:59-05:00","ApiError",409))["error"]=="NO_POINT_IN_TIME_DAY_UNIVERSE"
            forming=await curl("/strategies/STRAT-003-ORB/intraday?asOf=2026-11-19T09:40:00-05:00","IntradayScan")
            assert forming["universe"]==["TESTA"] and forming["universeSnapshot"]["sourceCount"]==2
            assert all(r["state"]=="WATCHING" and r["signalId"] is None for r in forming["items"])
            assert all(row["profile"]["overnight"] and row["status"]=="RESEARCH_ONLY" for row in swing["items"])
            await curl("/strategies?holdingHorizon=INVALID","ApiError",400)
            yoy=next(s for s in catalog["items"] if s["strategyId"]=="STRAT-002-SEC-EPS-YOY")
            exit_change=change|dict(expectedRevision=paused["revision"],strategyVersion=yoy["version"],
                requestedLimits=change["requestedLimits"]|dict(timedExitPolicy="CURRENT_GRANT_SESSION20_V1"))
            timed=await curl(endpoint,"AccountStrategy",200,exit_change,"exit-review","PUT")
            terms=json.loads(timed["canonicalGrant"])["timedExit"]
            assert terms["onAuthorityLoss"]=="FREEZE_ALERT_RECONCILE_REQUIRE_FRESH_SCOPED_APPROVAL"
            await curl(endpoint+"/grant","ApiError",403,
                dict(revision=timed["revision"],signatureHex=signature),"old-sig")
            fresh=signer.sign(timed["canonicalGrant"].encode()).hex()
            signed=await curl(endpoint+"/grant","AccountStrategy",200,
                dict(revision=timed["revision"],signatureHex=fresh),"signed-exit")
            assert signed["executionStatus"]=="QUALIFICATION_REQUIRED"
            basic=next(s for s in catalog["items"] if s["version"].endswith(".basic-iex-v1"))
            assert await curl("/strategies/"+basic["strategyId"],"Strategy")==basic
            await curl(endpoint,"ApiError",409,exit_change|dict(strategyVersion=basic["version"],
                expectedRevision=timed["revision"]),"basic-cannot-sign","PUT")
            bs=await curl("/trading/scans","Scan",202,dict(strategyVersion=basic["version"],session="2025-05-02"),"basic-scan")
            bw=await curl("/trading/watchlist?accountId="+a["accountId"]+"&scanId="+bs["scanId"],"Watchlist")
            assert bs["matched"]==1 and bw["items"][0]["eligibility"]=="RESEARCH_ONLY"
            assert bw["strategyResult"]["outcome"]=="MATCHES" and bw["strategyResult"]["itemsScanId"]==bs["scanId"]
            assert bw["items"][0]["evidence"]["conditions"][0]["measuredValue"]=="1.65"
            assert bw["strategyResult"]["issuerCoverage"]["checked"] is None  # imported fixture, unknown search universe
            yy=await curl("/trading/scans","Scan",202,dict(strategyVersion=yoy["version"],session="2025-05-02"),"sec-yoy")
            assert yy["matched"]==1 and yy["coverage"]=="PARTIAL"
            wy=await curl("/trading/watchlist?accountId="+a["accountId"]+"&scanId="+yy["scanId"],"Watchlist")
            sy="/trading/watchlist/"+wy["items"][0]["signalId"]
            assert bw["items"][0]["signalId"]!=wy["items"][0]["signalId"]
            ey=await curl(sy+"/evidence?accountId="+a["accountId"],"Evidence")
            assert ey["conditions"][0]["measuredValue"]=="1.65" and ey["conditions"][0]["threshold"]=="1.53"
            assert "0000320193-25-000057" in ey["citations"][0]
            await curl(sy+"/tickets","ApiError",409,dict(accountId=a["accountId"],signalRevision=1),"sec-ticket")
            await curl(sy+"/tickets","ApiError",400,dict(accountId=a["accountId"],signalRevision=1,
                         bidUsd="1.00",sector="test"),"untrusted-terms")
            strategy=next(s for s in catalog["items"] if s["strategyId"]=="STRAT-001-PEAD")
            assert await curl("/strategies/"+strategy["strategyId"],"Strategy")==strategy
            req=dict(strategyVersion=strategy["version"],session="2026-05-06")
            await curl("/trading/scans","ApiError",503,req,"before-source")
            packet=trading(p1=True)
            event={k:packet[k] for k in ("instrument","sourceRef","releaseAt","actual","consensus",
                "priorSurprises","bars","marketCapAtRelease")}
            event.update(symbol="A",asOf="2026-05-06T21:00:00Z",comparableBasis=True,eligibleCommonEquity=True)
            archive=dict(source="offline acceptance",evidenceClass="TEST_FIXTURE",session=req["session"],
                         universeComplete=True,events=[event])
            (tmp_path/"2026-05-06.json").write_text(json.dumps(archive))
            run=await curl("/trading/scans","Scan",202,req,"scan")
            assert run["evaluated"]==run["matched"]==1
            assert run==await curl("/trading/scans","Scan",202,req,"scan")
            assert [v["scanId"] for v in (await curl("/trading/scans","ScanPage"))["items"]][:2]==[run["scanId"],yy["scanId"]]
            watch=await curl("/trading/watchlist?accountId="+a["accountId"]+"&scanId="+run["scanId"],"Watchlist")
            candidate=watch["items"][0]
            assert candidate["eligibility"]=="RESEARCH_ONLY"
            sig="/trading/watchlist/"+candidate["signalId"]
            facts=await curl(sig+"/evidence?accountId="+a["accountId"],"Evidence")
            assert len(facts["conditions"])==5 and all(f["result"]=="PASS" for f in facts["conditions"])
            reject=await curl(sig+"/tickets","ApiError",409,dict(accountId=a["accountId"],signalRevision=1),"prepare")
            assert reject["error"]=="STRATEGY_NOT_PAPER_ELIGIBLE"
            endpoint="/research/decision-replays"
            schema="ReplayDecision"
            for i,packet in enumerate([household_packet(),trading(),trading(True)]):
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
            stale=trading()
            stale["quoteAt"]="2026-05-06T13:31:00Z"
            blocked=await curl(endpoint,schema,201,stale,"stale-quote")
            assert blocked["result"]["outcome"]=="BLOCKED"
            assert "QUOTE_STALE_OR_UNAVAILABLE" in blocked["result"]["reasons"]
            did=blocked["decisionId"]
            source=f"/research/decision-replays/{did}/explanation"
            original=await curl(source,"ReplayExplanation")
            events=await curl("/activity?decisionId="+did,"ActivityPage")
            assert [(e["kind"],e["resourceId"]) for e in events["items"]]==[("RESEARCH_REPLAY",did)]
            t=await curl("/threads","Thread",201,{"title":"Why blocked?","decisionId":did},"explain")
            thread_url="/threads/"+t["threadId"]
            assert t==await curl(thread_url,"Thread")
            assert t in (await curl("/threads","ThreadPage"))["items"]
            question={"expectedRevision":t["revision"],"text":"Why was this decision blocked?"}
            msg_url=thread_url+"/messages"
            answer=await curl(msg_url,"Message",200,question,"why")
            assert answer["citations"]==["/api/v1"+source] and answer["decisionRevision"]==1
            assert original["reasonCodes"][0] in answer["text"]
            assert answer==await curl(msg_url,"Message",200,question,"why")
            await curl(msg_url,"ApiError",409,question|{"expectedRevision":2},"wrong-revision")
            await curl(msg_url,"ApiError",503,question|{"text":"Forecast my returns"},"unavailable")
            assert original==await curl(source,"ReplayExplanation")
            history=await curl(msg_url,"MessagePage")
            assert [m["role"] for m in history["items"]]==["USER","ASSISTANT"]
            assert history["items"][-1]==answer
            import importlib.util
            if importlib.util.find_spec("nautilus_trader"):
                from app.research.decisions import Trading
                from app.research.nautilus_replay import Tick, run
                p1=trading(p1=True)
                api=await curl(endpoint,schema,201,p1,"sim-parity")
                tape=[Tick.model_validate(t) for t in json.loads(Path("examples/replay-quotes.json").read_text())]
                simulated=run(Trading.model_validate(p1),tape)
                assert simulated["decision"]=={k:v for k,v in api.items() if k!="decisionId"}
                bundle=json.dumps(dict(packet=p1,ticks=json.loads(Path("examples/replay-quotes.json").read_text()))).encode()
                d=sha256(bundle).hexdigest()
                (tmp_path/(d+".json")).write_bytes(bundle)
                trial=dict(datasetDigest=d,parameterDigest=api["policyDigest"],strategyVersion=strategy["version"],
                           window="DEVELOPMENT",trialRegistryId="development-1")
                prefix="/strategies/"+strategy["strategyId"]
                registration=await curl(prefix+"/backtests","Run",202,trial,"trial")
                await curl(prefix+"/backtests","ApiError",409,trial|{"window":"LOCKED_HOLDOUT"},"holdout")
                worker=await asyncio.create_subprocess_exec(sys.executable,"-m","app.research.trial_worker",
                    env={**os.environ,"DATABASE_URL":engine.url.render_as_string(hide_password=False),
                    "ENVIRONMENT":"test","INSTALLATION_ID":"curl","TRADING_MODE":"PAPER","BOT_MODE":"DISABLED",
                    "ALPACA_KEY_ID":"","ALPACA_SECRET_KEY":"","PEAD_RESEARCH_ARCHIVE":str(tmp_path)})
                assert await worker.wait()==0
                completed=await curl("/backtests/"+registration["runId"],"Run")
                assert completed["status"]=="COMPLETE"
                report=await curl("/research-reports/"+completed["evidenceId"],"ResearchReport")
                from decimal import Decimal
                assert Decimal(report["windows"][0]["netPnlUsd"])==Decimal("-268.50")
                assert (await curl(prefix+"/reports","ResearchReportPage"))["items"]==[report]
                trace=await curl("/backtests/"+completed["runId"]+"/trace","DevelopmentTrace")
                assert trace==simulated and trace["endingUnits"]=="0"
                from app.research.sec_yoy import EVENT_POLICY
                from app.research.decisions import digest
                from datetime import date,timedelta
                filing=json.loads(Path("examples/data/sec-yoy/2025-05-02.json").read_text())["filings"][0]
                day=date.fromisoformat(filing["filed"])
                calendar=[]
                while len(calendar)<21:
                    if day.weekday()<5 and day.isoformat()!="2025-05-26":
                        calendar.append(day.isoformat())
                    day+=timedelta(days=1)
                raw=json.dumps(dict(filings=[filing],sourceRef=filing["accession"],marketSourceRef="TEST_PRICES",
                    calendar=calendar,prices=[dict(cik=filing["cik"],session=day,open="100",close="102",
                    benchmarkOpen="200",benchmarkClose="202") for day in calendar])).encode()
                sha=sha256(raw).hexdigest()
                (tmp_path/(sha+".json")).write_bytes(raw)
                path="/strategies/"+yoy["strategyId"]
                terms=dict(strategyVersion=yoy["version"],datasetDigest=sha,parameterDigest=digest(EVENT_POLICY),
                           trialRegistryId="sec-development",window="DEVELOPMENT")
                accepted=await curl(path+"/backtests","Run",202,terms,"sec-trial")
                worker=await asyncio.create_subprocess_exec(sys.executable,"-m","app.research.trial_worker",
                    env={**os.environ,"DATABASE_URL":engine.url.render_as_string(hide_password=False),
                    "ENVIRONMENT":"test","INSTALLATION_ID":"curl","TRADING_MODE":"PAPER","BOT_MODE":"DISABLED",
                    "ALPACA_KEY_ID":"","ALPACA_SECRET_KEY":"","PEAD_RESEARCH_ARCHIVE":str(tmp_path)})
                assert await worker.wait()==0
                result=await curl("/backtests/"+accepted["runId"],"Run")
                study=await curl("/research-reports/"+result["evidenceId"],"ResearchReport")
                assert Decimal(study["gates"][0]["value"])==Decimal("0.01")
                assert (await curl(path+"/reports","ResearchReportPage"))["items"]==[study]
                assert (await curl(prefix+"/reports","ResearchReportPage"))["items"]==[report]
                from app.research.sec_portfolio import Bundle,POLICY as cost_policy
                from tests.research.test_sec_portfolio import sample
                raw=Bundle.model_validate(sample()).model_dump_json().encode()
                sha=sha256(raw).hexdigest()
                (tmp_path/(sha+".json")).write_bytes(raw)
                run=await curl(path+"/backtests","Run",202,terms|dict(datasetDigest=sha,
                        parameterDigest=digest(cost_policy),trialRegistryId="account-ledger"),"costed")
                worker=await asyncio.create_subprocess_exec(sys.executable,"-m","app.research.trial_worker",
                    env={**os.environ,"DATABASE_URL":engine.url.render_as_string(hide_password=False),
                    "ENVIRONMENT":"test","INSTALLATION_ID":"curl","TRADING_MODE":"PAPER","BOT_MODE":"DISABLED",
                    "ALPACA_KEY_ID":"","ALPACA_SECRET_KEY":"","PEAD_RESEARCH_ARCHIVE":str(tmp_path)})
                assert await worker.wait()==0
                result=await curl("/backtests/"+run["runId"],"Run")
                costed=await curl("/research-reports/"+result["evidenceId"],"ResearchReport")
                assert costed["assignedStatus"]=="INSUFFICIENT_DATA" and costed["windows"][0]["trades"]==1
            from app.models.job_lease import JobLease
            from app.services.sec_feed import register_universe
            from app.research.sec_yoy import BASIC_VERSION
            # One completed mirror batch with two checked issuers and no filings.
            day=date(2025,5,5)
            issuers=[dict(cik="0000320193",symbol="AAPL"),dict(cik="0000789019",symbol="MSFT")]
            async with async_sessionmaker(engine).begin() as db:
                uid=await register_universe(db,"test:curl","PAPER",day,json.dumps(dict(
                    sourceRef="test:membership",intervals=[dict(i,start="2025-05-05",knownAt="2025-05-05",
                    through="2099-01-01") for i in issuers])).encode())
                at=datetime.now(UTC)
                bid=await publish(db,"test:curl","PAPER",day,"NASDAQ_QUOTEMEDIA:"+uid+":"+"a"*64,b'{"filings":[]}')
                db.add(JobLease(scope="test:curl",job_kind="sec_intake",session_window=day.isoformat(),
                    cursor=bid,acquired_at=at,completed_at=datetime.now(UTC)))
            scan=await curl("/trading/scans","Scan",202,dict(strategyVersion=BASIC_VERSION,session=day.isoformat()),"empty-coverage")
            zero=(await curl(f"/trading/watchlist?accountId={a['accountId']}&scanId={scan['scanId']}","Watchlist"))["strategyResult"]
            assert (zero["outcome"],zero["evaluated"],zero["matched"])==("NO_MATCHES",0,0)
            assert zero["issuerCoverage"]["expected"]==zero["issuerCoverage"]["checked"]==issuers
            assert zero["issuerCoverage"]["universeRevision"]==uid
            # The scheduled scan for the due day has no input batch. Use the real worker.
            endpoint=f"/trading/accounts/{taxable}/strategy"
            latest=(await curl(endpoint,"AccountStrategyStatus"))["activation"]
            await curl(endpoint,"AccountStrategy",200,dict(strategyVersion=BASIC_VERSION,enabled=True,
                expectedRevision=latest["revision"]),"missing-source","PUT")
            process=await asyncio.create_subprocess_exec(sys.executable,"-m","app.strategy_worker","--once",env=wenv)
            assert await process.wait()==0
            failed=(await curl("/trading/watchlist?accountId="+taxable,"Watchlist"))["strategyResult"]
            assert failed["outcome"]=="UNAVAILABLE" and failed["matched"] is None
            assert "SEC_FILING_BATCH_MISSING" in failed["reasonCodes"]
            assert failed["issuerCoverage"]["expected"]==issuers and failed["issuerCoverage"]["checked"] is None
        finally:
            proc.terminate()
            await proc.wait()
