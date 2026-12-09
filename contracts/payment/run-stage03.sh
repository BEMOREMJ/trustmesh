#!/usr/bin/env bash
set -euo pipefail

cd -- "$(dirname -- "${BASH_SOURCE[0]}")"
purchase_id=d189e0de-2022-4b73-802e-9c438474d2b7
if [[ -e ".stage03-runtime/$purchase_id.jsonl" ]]; then
    echo 'This purchase already has an attempt. Run node stage03.mjs reconcile.'
    exit 1
fi

stage02="$HOME/source/TrustMesh-Stage02-WireFix"
export TRUSTMESH_PYTHON="$(cygpath -w "$stage02/.venv/Scripts/python.exe")"
export TRUSTMESH_REGISTRY_READER="$(cygpath -w "$stage02/contracts/registry-read.mjs")"

buyer=3HA8HjQA6txkABZK5m7CegcafdsuhKm2E5WbPQeBhDiyAhinuN
sponsor=3GQAw764c7QCNcQrZLRLPb4ShozoMan5Lh7yCmMw2y9f76ajbT
node preflight.mjs "$buyer" "$sponsor" 7500000
printf '%s\n' "Stage 03 purchase $purchase_id" 'Westlands café report on Concordium Testnet.'
printf '%s\n' 'Purchase amount 0.10 test CCD. Sponsor limit 7.50 test CCD.'
read -r -p 'Type PAY 0.10 TEST CCD MAX SPONSOR FEE 7.50 TEST CCD to authorize: ' TRUSTMESH_PAY_APPROVAL
[[ "$TRUSTMESH_PAY_APPROVAL" == 'PAY 0.10 TEST CCD MAX SPONSOR FEE 7.50 TEST CCD' ]] || exit 1
read -r -s -p 'Buyer Testnet signing key (local input): ' TRUSTMESH_BUYER_SIGN_KEY
printf '\n'
read -r -s -p 'Sponsor Testnet signing key (local input): ' TRUSTMESH_SPONSOR_SIGN_KEY
printf '\n'
if [[ ! "$TRUSTMESH_BUYER_SIGN_KEY" =~ ^[[:xdigit:]]{64}$ || ! "$TRUSTMESH_SPONSOR_SIGN_KEY" =~ ^[[:xdigit:]]{64}$ ]]; then
    echo 'Expected two 64-hex Testnet signing keys.'
    exit 1
fi
export TRUSTMESH_PAY_APPROVAL TRUSTMESH_BUYER_SIGN_KEY TRUSTMESH_SPONSOR_SIGN_KEY
exec node stage03.mjs paid
