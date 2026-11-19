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
    assert sha256(raw).hexdigest() == "01b297b5fe649de16f07124b08158200b280ca0942b59520563a7f90f02e1769"
    spec = yaml.safe_load(raw)
    secret = secrets.token_urlsafe(40)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        proc = await asyncio.create_subprocess_exec(sys.executable, "-m", "uvicorn", "app.main:app",
            "--fd", str(sock.fileno()), "--log-level", "error", pass_fds=(sock.fileno(),), env={
                **os.environ, "DATABASE_URL": engine.url.render_as_string(hide_password=False),
                "ENVIRONMENT": "test", "TRADING_MODE": "PAPER", "BOT_MODE": "DISABLED",
                "OWNER_SUBJECT": "desk-test", "DESK_ASSERTION_SECRET": secret,
                "INSTALLATION_ID": "curl", "DESK_ISSUER": "fixture", "DESK_AUDIENCE": "fixture",
                "PEAD_SCAN_ARCHIVE":str(tmp_path),"PEAD_RESEARCH_ARCHIVE":str(tmp_path),
                "SEC_YOY_ARCHIVE":str(Path("examples/data/sec-yoy").resolve())})
        now = int(time.time())
        token = jwt.encode(dict(sub="desk-test", scope="test:curl", mode="PAPER", iss="fixture",
                                aud="fixture", iat=now, exp=now+180), secret, algorithm="HS256")

        async def curl(path, schema, status=200, body=None, key=None):
            args = ["curl", "--disable", "--silent", "--show-error", "--noproxy", "*", "--max-time", "8",
                    "--config", "-", "-w", "\n%{http_code}", f"http://127.0.0.1:{port}/api/v1{path}"]
            if body is not None:
                args.extend(["--json", json.dumps(body)])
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
            from examples.decision_packets import household as household_packet, trading
            catalog=await curl("/strategies","StrategyPage")
            yoy=next(s for s in catalog["items"] if s["strategyId"]=="STRAT-002-SEC-EPS-YOY")
            yy=await curl("/trading/scans","Scan",202,dict(strategyVersion=yoy["version"],session="2025-05-02"),"sec-yoy")
            assert yy["matched"]==1 and yy["coverage"]=="PARTIAL"
            wy=await curl("/trading/watchlist?accountId="+a["accountId"],"Watchlist")
            sy="/trading/watchlist/"+wy["items"][0]["signalId"]
            ey=await curl(sy+"/evidence?accountId="+a["accountId"],"Evidence")
            assert ey["conditions"][0]["measuredValue"]=="1.65" and ey["conditions"][0]["threshold"]=="1.53"
            assert "0000320193-25-000057" in ey["citations"][0]
            await curl(sy+"/tickets","ApiError",409,dict(accountId=a["accountId"],signalRevision=1),"sec-ticket")
            strategy=catalog["items"][0]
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
            assert (await curl("/trading/scans","ScanPage"))["items"]==[run,yy]
            watch=await curl("/trading/watchlist?accountId="+a["accountId"],"Watchlist")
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
        finally:
            proc.terminate()
            await proc.wait()
