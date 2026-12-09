# TrustMesh Stage 01

A credential-free foundation for an agent that buys one Nairobi market-location intelligence report. Python enforces a typed purchase policy, SQLite records one payment attempt per purchase, and a fixture exercises the workflow and recovery. The FastAPI service exposes `GET /health`. The TypeScript contract describes the future Concordium settlement adapter.

## Windows 11 PowerShell

Use Python 3.12. Download the source package, extract it, and enter the project directory. Verify the archive's SHA-256 against the Stage 01 handoff before extracting.

```powershell
Get-FileHash .\TrustMesh_Stage_01_Source.zip -Algorithm SHA256
Expand-Archive .\TrustMesh_Stage_01_Source.zip -DestinationPath .\TrustMesh-Stage01
Set-Location .\TrustMesh-Stage01\trustmesh-stage01
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m pytest -q
.\.venv\Scripts\python.exe -m trustmesh.fixtures
.\.venv\Scripts\python.exe -m uvicorn trustmesh.api:app --host 127.0.0.1 --port 8000
```

The virtual environment isolates dependencies. Calling its Python directly avoids changing PowerShell's script execution policy. The requirements pin the runtime and test dependencies. Pytest checks the purchase, denial, concurrency and recovery paths. The fixture uses a fresh temporary database and fixed clock. Its success and denial outcomes and report digest are repeatable. The generated attempt identifier and mock transaction identifier vary by run.

From a second PowerShell window, `Invoke-RestMethod http://127.0.0.1:8000/health` should return `status=ok` and `mode=fixture`. Stop Uvicorn with Ctrl+C. For the TypeScript contract check, run `npm exec --yes --package typescript@5.9.3 -- tsc --strict --noEmit --target ES2022 contracts/settlement.ts` with Node installed.

On Linux or macOS use `python3.12 -m venv .venv` and substitute `.venv/bin/python` for the virtual environment executable.

## Where to look

| Purpose | Path |
| --- | --- |
| Strict data models and adapter ports | `trustmesh/contracts.py` |
| Authorization and identity binding | `trustmesh/policy.py` |
| State transitions and recovery | `trustmesh/workflow.py` |
| Reservations, attempts, receipts, fulfillment and events | `trustmesh/store.py` |
| Offline rehearsal | `trustmesh/fixtures.py` |
| Stage 03 signer interface | `contracts/settlement.ts` |
| Verification | `tests/test_foundation.py` |

The rehearsal sends no network requests and uses synthetic identities, receipts and report data. Keep the example environment values blank for the rehearsal. A production-facing purchase route requires authenticated owner policy configuration and the live adapters described in the Stage 01 handoff.

## Stage 03 payment checks

From `contracts/payment`, run `npm ci` to install the original Stage 00 lockfile and `npm run dry` to exercise two unsigned 402 challenges on loopback. The challenge uses the expected Stage 02 recipient and a public fixture sponsor address. The provider fixture has no signing path.

Run `node preflight.mjs BUYER_PUBLIC_ADDRESS SPONSOR_PUBLIC_ADDRESS` to read the three finalized Testnet account balances and estimate the sponsor fee for the unsigned native CCD transfer. The estimate uses the pinned SDK transaction shape and the same finalized block's fee parameters. This check needs public addresses only. The preflight estimate still needs a live signing-boundary fee check against the owner-approved maximum.

`trustmesh/settlement.py` claims a durable attempt before calling a signing adapter and persists the full block-item hash candidate before its broadcast callback. Once the callback returns, the node's hash takes priority. The independent reader in `contracts/payment/finalized.mjs` can query a public transaction hash without signing. The workflow still verifies the finalized transfer fields and rejects cross-purchase use of a receipt.

The bounded Stage 03 signing fixture and authenticated report route run on loopback. Run the owner launcher in Git Bash with bash contracts/payment/run-stage03.sh from the repository root. If the result is unclear, use node contracts/payment/stage03.mjs reconcile to read the saved attempt and recover any finalized report without signing. The live Render payment route remains outstanding. Keep the facilitator private and run `npm audit --omit=dev` against the locked tree from an npm-connected session. The Stage 00 lockfile includes the `uuid` advisory GHSA-w5hq-g745-h8pq.

## Stage 04 unpaid review

The provider adds a typed quote request to the existing authenticated A2A 1.0
`SendMessage` endpoint. It issues one immutable quote per purchase ID and stores
it in SQLite. The authenticated report URL emits x402 v2 payment requirements
for native CCD. The default review leaves settlement disabled. A request
carrying a `PAYMENT-SIGNATURE` then receives HTTP 503.

Enable the routes only with the existing Stage 02 card bytes, card digest and
provider bearer configured. Set `TRUSTMESH_PROVIDER_DB` to an absolute SQLite
file path on a **confirmed persistent disk mount** and keep the existing ASGI
entry point `trustmesh.provider:app`. The public Agent Card is the original
identity release and advertises skill discovery. Its x402 capability flag
remains as anchored. Changing its bytes requires a separately verified
release and owner approval.

From the repository root on the connected owner machine:

```bash
python -m pytest -q
node --test contracts/payment/stage03.test.mjs
python -m trustmesh.stage04 --verify-revoked
python -m trustmesh.stage04
```

The first command tests the Python workflow and the local HTTP adapter.
The second runs Stage 03's fee-guard fixtures. The third reads finalized
Testnet token 44 and checks it has revoked status. The fourth prompts for the
existing provider bearer privately and uses the registry service's existing
REST mirror of the MCP lookup, the finalized node and card verifier, the
hosted A2A endpoint and the same-origin unpaid report URL. It prints the
correlation IDs, quote digest, refreshed identity block and challenge terms.
It requires explicit approval for a future purchase and has no signer.
Install the registry node reader's pinned dependencies using the Stage 02
instructions, or point `--registry-reader` at the verified existing reader.

### Owner-local settlement candidate

The optional candidate keeps both keys and the official x402 Exact facilitator
in the owner-operated process. The hosted provider receives the partially
signed x402 payload, records its SHA-256 against the quote and returns 202 while
settlement is pending. The owner process calls the official verifier and
settler in-process and journals the candidate hash before submission. It
sends the corresponding finalized receipt through a separate authenticated
confirmation endpoint. The provider independently reads the Testnet node,
persists the receipt and report, and returns the report with
`PAYMENT-RESPONSE`. The authenticated confirmation and 202 are TrustMesh
extensions to the one-request x402 flow. No facilitator port is opened.

For the paid provider, use authenticated `GET /ready` with the existing buyer
bearer to check PostgreSQL and the Concordium Testnet node. It returns HTTP 503
when settlement is unavailable. Keep `GET /health` as the process liveness
endpoint.

The hosted paid path uses PostgreSQL. Set
`TRUSTMESH_PROVIDER_DATABASE_URL` to the dedicated Render Postgres internal
connection URL. With the confirmation token unset, repeat the unpaid preflight
to check the database-backed deployment. PostgreSQL takes precedence over
`TRUSTMESH_PROVIDER_DB`. Start with a fresh purchase so the earlier temporary
SQLite quote does not need migration.

After paid deployment approval, the Render build needs
`pip install -r requirements.txt && npm ci --omit=dev --prefix contracts/payment`.
Review the dependency audit from a connected environment before enabling
the confirmation endpoint. Set a distinct high-entropy
`TRUSTMESH_CONFIRMATION_TOKEN` on Render and give the same token to the
owner's local checkout through its private prompt. The paid app requires
PostgreSQL and checks the node's Testnet genesis and latest finalized block
before serving. Keep both signer keys for this owner-local x402 flow in the local process.

Once hosted preflight succeeds, run `node contracts/payment/preflight.mjs BUYER SPONSOR`
with the two public addresses to estimate the fee and check account balances.
Agree a fresh cap and get approval for one new transfer before running
`python -m trustmesh.stage04_checkout pay --state .stage04-runtime --max-fee-microccd APPROVED_INTEGER`.
If the Concordium REST discovery service rejects the pinned badge lookup, the
checkout accepts `--direct` and still verifies finalized identity and the
anchored Agent Card. Use `--registry-reader` with the path to the working
Stage 02 reader if its Node dependencies live in a separate checkout.
The owner enters the local keys and explicitly approves the displayed quote.
The checkout prints the purchase ID before the signing step.

To recover an uncertain or completed attempt, use
`python -m trustmesh.stage04_checkout reconcile --state .stage04-runtime --purchase-id PURCHASE_UUID`.
This authenticates, re-reads the saved candidate or canonical hash and fetches
the same report. It has no signing step. An existing local attempt blocks
another signing operation in the same state directory. A separate purchase
requires new approval. Keep the SQLite file and journal together.

## Private browser rehearsal

Run `python -m uvicorn trustmesh.console:app --host 127.0.0.1 --port 8765` using the pinned Python environment and open http://127.0.0.1:8765 on the same computer. The preview uses fixture provider, payment and fulfillment adapters. It needs no credentials. Keep the server bound to loopback for single-owner review.

Quotes, approvals, simulated receipts and reports persist in the ignored `.preview/rehearsals.sqlite3` database. Set `TRUSTMESH_PREVIEW_DB` to choose a separate preview database. A saved purchase URL reloads the original result from that database.

The storefront offers one Testnet pilot candidate and two additional synthetic services. All storefront checkout uses the no-funds rehearsal, including the Testnet candidate. Purchase activity and recorded Testnet evidence have separate views.

The recorded Testnet view serves selected fields from the accepted Stage 04 buyer record, including the original synthetic report. Its SHA-256 matches the funded report digest. The view serves historical data and never contacts the Testnet signer or hosted provider.

## Public Testnet checkout

This Testnet pilot sells the synthetic Westlands café report for 0.10 test CCD.
The buyer sets a spending cap, consents to the two request fields, and connects Concordium Wallet for Web.
The wallet signs a one-time ownership challenge before the buyer reviews and
approves the sponsored payment in the wallet. Render verifies the anchored provider and
Testnet accounts, then computes an upper estimate from the signed energy and the
rates visible at the best and latest finalized blocks, including rate updates
scheduled through the signed expiry. Missing, stale or unrecognized fee evidence
blocks signing. The estimate must be at most 7.50 test CCD.

The Concordium transaction header limits energy. A new chain rate update can
take effect after the checks and before inclusion, so the finalized CCD fee can
exceed the estimate. Signing is disabled by default. PostgreSQL counts up to 100
issued sponsorship authorizations and binds each completed purchase to its
verified buyer wallet. An expired wallet authorization can be replaced once a
finalized block establishes that the original transfer cannot settle. Each
replacement counts separately. Reconnecting and verifying the same Testnet wallet retrieves the
existing report and receipt. The browser checkout uses the wallet's native
sponsored-transfer API.

Deploy the existing Render provider from the merged branch using its current
card generation, PostgreSQL, build and start settings. Render settings for the
browser checkout:

- TRUSTMESH_JUDGE_SPONSOR_SIGN_KEY is the 64-character lowercase hexadecimal
  signing key for the pinned Testnet sponsor account, credential 0, key 0.
  Keep this credential in Render's service environment. The buyer signs only
  in their wallet.
- TRUSTMESH_JUDGE_ACCEPT_RATE_CHANGE_RISK defaults to false. For a funded
  Testnet demo, set it to true only if you accept the possibility that a new
  chain rate update raises the finalized fee above 7.50 test CCD. Keep it false
  if 7.50 test CCD must be a guaranteed on-chain limit. Wallet verification,
  quotes and recovery remain available with the sponsor key configured.

Import the GitHub repository into Netlify on the main branch. netlify.toml
defines the static build and the same-origin proxy to the existing Render
service. Netlify needs no sponsor signing credentials. To build the static
site locally after npm ci --omit=dev --prefix contracts/payment, run
node contracts/payment/build-judge-site.mjs.

Run python -m pytest -q and node --test contracts/payment/*.test.mjs for the
policy, signing serialization, reconciliation, and fixture regressions.
For a live acceptance run, compare the transaction and report digests before
and after reopening checkout and verifying the same Testnet wallet in a fresh tab.
