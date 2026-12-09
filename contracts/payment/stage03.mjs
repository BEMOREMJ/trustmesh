import { createHash, randomBytes } from 'node:crypto';
import { once } from 'node:events';
import { appendFileSync, closeSync, mkdirSync, openSync, readFileSync } from 'node:fs';
import { spawnSync } from 'node:child_process';
import { resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { performance } from 'node:perf_hooks';
import express from 'express';
import { AccountAddress, AccountTransactionType, BlockHash, CcdAmount, TransactionHash, buildBasicAccountSigner, convertEnergyToMicroCcd } from '@concordium/web-sdk';
import { ConcordiumGRPCNodeClient, credentials } from '@concordium/web-sdk/nodejs';
import { Transaction } from '@concordium/web-sdk/transactions';
import { CONCORDIUM_TESTNET_CAIP2 as network, getExplorerTxUrl, toConcordiumFacilitatorSigner } from '@x402/concordium';
import { ExactConcordiumScheme as ClientScheme } from '@x402/concordium/exact/client';
import { ExactConcordiumScheme as FacilitatorScheme } from '@x402/concordium/exact/facilitator';
import { ExactConcordiumScheme as ServerScheme } from '@x402/concordium/exact/server';
import { x402Client } from '@x402/core/client';
import { x402Facilitator } from '@x402/core/facilitator';
import { decodePaymentRequiredHeader, decodePaymentResponseHeader, encodePaymentSignatureHeader } from '@x402/core/http';
import { HTTPFacilitatorClient } from '@x402/core/server';
import { paymentMiddleware, x402ResourceServer } from '@x402/express';

const host = 'grpc.testnet.concordium.com';
const port = 20000;
const genesis = '4221332d34e1694168c2a0c0b3fd0f273809612cb13d000d5c2e00e85f50f796';
const amount = '100000';
const purchaseId = 'd189e0de-2022-4b73-802e-9c438474d2b7';
const provider = '3J3EkuncTnNJeFZzcyCvuPZhS2QH1dCvDpA3b3P5Su381Eay9Y';
const buyerAddress = '3HA8HjQA6txkABZK5m7CegcafdsuhKm2E5WbPQeBhDiyAhinuN';
const sponsorAddress = '3GQAw764c7QCNcQrZLRLPb4ShozoMan5Lh7yCmMw2y9f76ajbT';
const feeLimit = 7_500_000n;
const runtimeDir = resolve(import.meta.dirname, '.stage03-runtime');
const attemptFile = resolve(runtimeDir, purchaseId + '.jsonl');
const approval = 'PAY 0.10 TEST CCD MAX SPONSOR FEE 7.50 TEST CCD';
const mode = process.argv[2];
const dry = mode === 'dry';
// Public testnet address labels for challenge generation only.
const dryRoles = {
  sponsor: '3oPfuWN3BfDHa2GFstC9SkrSFkTWFKdrg2c9cLdpGjphewLJeL',
  provider,
};
const reportContent = 'Synthetic Westlands location comparison for the TrustMesh Stage 03 test.';
const started = performance.now();
const servers = [];
let phase = 'startup';
let evidenceEnabled = false;
class ProbeError extends Error {}

function requireCheck(condition, reason) {
  if (!condition) throw new ProbeError(reason);
}
function record(event, fields = {}) {
  const line = JSON.stringify({ event, atUtc: new Date().toISOString(), elapsedMs: Math.round(performance.now() - started), ...fields });
  if (evidenceEnabled) appendFileSync(attemptFile, line + '\n', { flush: true });
  console.log(line);
}
function parseRoles() {
  const roles = {
    buyer: buyerAddress, provider, sponsor: sponsorAddress,
  };
  for (const [role, address] of Object.entries(roles)) {
    try {
      requireCheck(address, 'missing address');
      AccountAddress.fromBase58(address);
    } catch {
      throw new ProbeError('Enter a valid public Testnet address for ' + role + '.');
    }
  }
  requireCheck(new Set(Object.values(roles)).size === 3, 'Buyer, provider and sponsor must be distinct accounts.');
  return roles;
}
export function chain() {
  return new ConcordiumGRPCNodeClient(host, port, credentials.createSsl(), { timeout: 12000 });
}
async function verifyNetwork(node) {
  phase = 'testnet genesis';
  const info = await node.getConsensusStatus();
  requireCheck(BlockHash.toHexString(info.genesisBlock) === genesis, 'Testnet genesis mismatch.');
  return info;
}
export async function checkAccounts(node, roles) {
  const info = await verifyNetwork(node);
  phase = 'testnet account checks';
  const accounts = Object.fromEntries(await Promise.all(Object.entries(roles).map(async ([role, address]) => {
    try {
      const account = await node.getAccountInfo(AccountAddress.fromBase58(address), info.lastFinalizedBlock);
      requireCheck(account.accountAddress.toString() === address, 'Use the canonical wallet address for ' + role + '.');
      return [role, account];
    } catch (error) {
      if (error instanceof ProbeError) throw error;
      throw new ProbeError('Could not read finalized Testnet account for ' + role + ' (gRPC code ' + (Number.isInteger(error.code) ? error.code : 'unknown') + ').');
    }
  })));
  requireCheck(new Set(Object.values(accounts).map(account => String(account.accountIndex))).size === 3, 'Use three distinct Testnet accounts.');
  for (const role of ['buyer', 'sponsor']) {
    const account = accounts[role];
    const publicKeys = account.accountCredentials[0]?.value?.contents?.credentialPublicKeys;
    requireCheck(account.accountThreshold === 1 && publicKeys?.threshold === 1 && publicKeys.keys[0],
      'The local signer requires a single signature from credential 0, key 0 for ' + role + '.');
  }
  const available = Object.fromEntries(Object.entries(accounts).map(([role, account]) => [role, CcdAmount.toMicroCcd(account.accountAvailableBalance).toString()]));
  record('accounts_read', { network, roles, availableMicroCCD: available, finalizedBlock: info.lastFinalizedBlock.toString() });
  requireCheck(BigInt(available.buyer) >= BigInt(amount), 'Buyer needs at least 0.1 test CCD available.');
  requireCheck(BigInt(available.sponsor) > 0n, 'Sponsor needs test CCD to pay the fee.');
  return accounts;
}
export function basicSigner(role) {
  const keyName = 'TRUSTMESH_' + role.toUpperCase() + '_SIGN_KEY';
  const key = process.env[keyName];
  delete process.env[keyName];
  requireCheck(typeof key === 'string' && /^[0-9a-f]{64}$/i.test(key), 'Expected a 64-hex test signing key for ' + role + '.');
  return buildBasicAccountSigner(key);
}
function pinnedTerms(terms, roles) {
  return terms?.network === network && terms.scheme === 'exact' && terms.asset === 'CCD'
    && terms.amount === amount && terms.payTo === roles.provider && terms.maxTimeoutSeconds === 60
    && terms.extra?.feePayer === roles.sponsor && terms.extra.paymentFlow === 'upfront';
}
async function listen(app) {
  const server = app.listen(0, '127.0.0.1');
  servers.push(server);
  await once(server, 'listening');
  return 'http://127.0.0.1:' + server.address().port;
}
function launchFacilitator(signer, roles, context) {
  const facilitator = new x402Facilitator().register(network, new FacilitatorScheme({
    signer, requireFinalization: true, finalizationTimeoutMs: 60000,
  }));
  const app = express();
  const token = randomBytes(32).toString('hex');
  const auth = { Authorization: 'Bearer ' + token };
  app.use((req, res, next) => {
    if (req.headers.authorization !== auth.Authorization) return res.status(403).end();
    next();
  });
  app.use(express.json({ limit: '32kb' }));
  app.get('/supported', (_req, res) => res.json(facilitator.getSupported()));
  const reject = { success: false, network, transaction: '', errorReason: 'purchase_attempt_unavailable' };
  let settleStarted = false;
  function bound(payload, terms) {
    return payload?.x402Version === 2 && payload.resource?.url === context.resourceUrl
      && pinnedTerms(payload.accepted, roles) && pinnedTerms(terms, roles)
      && payload.payload?.signedTransaction?.header?.sender === roles.buyer;
  }
  app.post('/verify', async (req, res) => {
    const { paymentPayload, paymentRequirements } = req.body ?? {};
    if (dry || !context.armed || !bound(paymentPayload, paymentRequirements)) {
      return res.json({ isValid: false, invalidReason: 'purchase_terms_unapproved' });
    }
    const result = await facilitator.verify(paymentPayload, paymentRequirements);
    return res.json(result.isValid ? { isValid: true, payer: result.payer } : { isValid: false, invalidReason: 'exact_verification_failed' });
  });
  app.post('/settle', async (req, res) => {
    const { paymentPayload, paymentRequirements } = req.body ?? {};
    if (dry || !context.armed || settleStarted || !bound(paymentPayload, paymentRequirements)) return res.json(reject);
    settleStarted = true;
    const clock = performance.now();
    const verified = await facilitator.verify(paymentPayload, paymentRequirements);
    record('exact_verify', { valid: verified.isValid, tookMs: Math.round(performance.now() - clock), purchaseId: context.purchaseId });
    if (!verified.isValid || verified.payer !== roles.buyer) return res.json(reject);
    const result = await facilitator.settle(paymentPayload, paymentRequirements);
    record('facilitator_settle', { success: result.success, purchaseId: context.purchaseId });
    if (!result.success || result.network !== network || result.payer !== roles.buyer
        || result.transaction !== context.finalizedHash) return res.json(reject);
    context.settled = result.transaction;
    return res.json(result);
  });
  app.use((_error, _req, res, _next) => res.status(500).json(reject));
  return { app, auth };
}
async function startProvider(signer, roles, context) {
  const facil = launchFacilitator(signer, roles, context);
  const facilitatorUrl = await listen(facil.app);
  const client = new HTTPFacilitatorClient({
    url: facilitatorUrl, timeoutMs: 85000,
    createAuthHeaders: async () => ({ supported: facil.auth, verify: facil.auth, settle: facil.auth }),
  });
  const support = await client.getSupported();
  requireCheck(support.kinds.some(kind => kind.x402Version === 2 && kind.scheme === 'exact'
    && kind.network === network && kind.extra?.feePayer === roles.sponsor), 'Facilitator did not advertise the pinned scheme and sponsor.');
  record('supported', { network, scheme: 'exact', x402Version: 2, sponsor: roles.sponsor, endpoint: facilitatorUrl + '/supported' });
  const server = new x402ResourceServer(client).register(network, new ServerScheme());
  const app = express();
  const route = '/v1/purchases/' + context.purchaseId + '/report';
  app.use((req, res, next) => {
    if (req.headers.authorization !== context.auth) return res.status(401).end();
    next();
  });
  app.use(paymentMiddleware({ ['GET ' + route]: { accepts: [{
    scheme: 'exact', network, payTo: roles.provider, maxTimeoutSeconds: 60,
    price: { amount, asset: 'CCD' }, extra: { paymentFlow: 'upfront' },
  }], description: 'Synthetic Nairobi market-location report', mimeType: 'application/json' } }, server));
  app.get(route, (_req, res) => {
    if (!context.settled) return res.status(409).end();
    context.deliveries++;
    return res.json({ purchaseId: context.purchaseId, quoteId: context.quoteId, transaction: context.settled, report: reportContent });
  });
  context.resourceUrl = await listen(app) + route;
}

async function unpaidChallenge(roles, context) {
  phase = 'HTTP 402 challenge';
  const response = await fetch(context.resourceUrl, { headers: { Authorization: context.auth }, signal: AbortSignal.timeout(10000), redirect: 'error' });
  requireCheck(response.status === 402, 'Expected the report to remain gated with HTTP 402.');
  requireCheck(!(await response.text()).includes(reportContent), 'The unpaid response leaked report material.');
  const challenge = decodePaymentRequiredHeader(response.headers.get('payment-required'));
  requireCheck(challenge.x402Version === 2 && challenge.resource?.url === context.resourceUrl
    && challenge.accepts.length === 1 && pinnedTerms(challenge.accepts[0], roles), 'Challenge does not match the approved purchase.');
  record('unpaid_402', { status: 402, purchaseId: context.purchaseId, terms: challenge.accepts[0] });
  return challenge;
}
async function summarizeFinalized(node, hash, roles, context = {}) {
  const result = await node.getBlockItemStatus(TransactionHash.fromHexString(hash));
  const summary = result?.outcome?.summary;
  if (result?.status !== 'finalized') {
    return { hash, status: result?.status ?? 'unknown', explorer: getExplorerTxUrl(network, hash) };
  }
  const successful = summary?.transactionType === 'transfer'
    && summary.sender?.toString() === roles.buyer && summary.transfer?.to?.toString() === roles.provider
    && CcdAmount.toMicroCcd(summary.transfer.amount).toString() === (context.amount ?? amount)
    && summary.sponsor?.sponsor?.toString() === roles.sponsor
    && CcdAmount.toMicroCcd(summary.sponsor.cost) <= (context.feeLimit ?? feeLimit);
  return {
    hash, status: 'finalized', successful, network, explorer: getExplorerTxUrl(network, hash),
    block: result.outcome.blockHash.toString(), type: summary?.transactionType,
    buyer: summary?.sender?.toString(), recipient: summary?.transfer?.to?.toString(),
    asset: summary?.transfer ? 'CCD' : undefined,
    amountMicroCCD: summary?.transfer ? CcdAmount.toMicroCcd(summary.transfer.amount).toString() : undefined,
    sponsor: summary?.sponsor?.sponsor?.toString(),
    sponsorFeeMicroCCD: summary?.sponsor ? CcdAmount.toMicroCcd(summary.sponsor.cost).toString() : undefined,
  };
}
export async function verifyFee(node, roles, context, signed) {
  const cap = context.feeLimit ?? feeLimit;
  const log = context.log ?? record;
  const transaction = Transaction.signableFromJSON(signed);
  const { header, payload } = transaction;
  const now = BigInt(Math.floor(Date.now() / 1_000));
  requireCheck(transaction.version === 1 && header.sender.toString() === roles.buyer
    && header.sponsor?.account.toString() === roles.sponsor
    && header.numSignatures === 1n && header.sponsor.numSignatures === 1n
    && header.expiry.expiryEpochSeconds > now && header.expiry.expiryEpochSeconds <= BigInt(context.expiresAt)
    && payload.type === AccountTransactionType.Transfer && payload.toAddress.toString() === roles.provider
    && CcdAmount.toMicroCcd(payload.amount).toString() === (context.amount ?? amount), 'Signed native transfer differs from authorized terms.');
  const info = await verifyNetwork(node);
  const block = info.bestBlock;
  const energy = Transaction.getEnergyCost(transaction);
  const [params, sponsorAccount] = await Promise.all([
    node.getBlockChainParameters(block),
    node.getAccountInfo(AccountAddress.fromBase58(roles.sponsor), block),
  ]);
  // This fixture uses a short expiry and declines to sign if the node reports queued chain updates.
  for await (const _update of node.getBlockPendingUpdates(block, AbortSignal.timeout(8_000))) {
    throw new ProbeError('Pending chain parameter update. Sponsor approval must be reviewed again.');
  }
  requireCheck(header.expiry.expiryEpochSeconds > BigInt(Math.floor(Date.now() / 1_000)), 'Signed transaction expired during fee verification.');
  const fee = BigInt(CcdAmount.toMicroCcd(convertEnergyToMicroCcd(energy, params)));
  requireCheck(fee > 0n && fee <= cap && CcdAmount.toMicroCcd(sponsorAccount.accountAvailableBalance) >= fee,
    'Estimated sponsor fee exceeds the cap or available balance.');
  log('sponsor_fee_guard', { feeMicroCCD: fee.toString(), limitMicroCCD: cap.toString(),
    energy: energy.value.toString(), block: BlockHash.toHexString(block) });
  return sponsorAccount;
}

export async function verifySponsoredTransaction(node, roles, context, signed) {
  context.sponsorPhase = 'pre_broadcast_fee_check';
  const signable = Transaction.signableFromJSON(signed);
  const sponsorAccount = await verifyFee(node, roles, context, signed);
  context.sponsorPhase = 'sponsor_signature_verification';
  const valid = await Transaction.verifySignature(signable, signable.signatures.sponsor, sponsorAccount);
  (context.log ?? record)('sponsor_signature_check', { valid, purchaseId: context.purchaseId });
  requireCheck(valid, 'Sponsor signature failed local verification.');
  return signable;
}

export function safeSponsor(node, roles, context) {
  const log = context.log ?? record;
  const delegate = toConcordiumFacilitatorSigner(roles.sponsor, basicSigner('sponsor'), {
    host, port, useTls: true, network,
  });
  let attempted = false;
  return {
    ...delegate,
    async getAccountInfo(address) {
      return node.getAccountInfo(AccountAddress.fromBase58(address));
    },
    async addSponsorSignature(signed) {
      context.sponsorPhase = 'pre_sponsor_fee_check';
      await verifyFee(node, roles, context, signed);
      context.sponsorPhase = 'add_sponsor_signature';
      const sponsored = await delegate.addSponsorSignature(signed);
      context.sponsorPhase = 'sponsor_signature_added';
      return sponsored;
    },
    async submitTransaction(signed) {
      context.sponsorPhase = 'pre_broadcast_guard';
      requireCheck(context.armed && !attempted, 'Only one submission is allowed.');
      attempted = true;
      const signable = await verifySponsoredTransaction(node, roles, context, signed);
      const finalized = Transaction.finalize(signable);
      const hash = createHash('sha256').update(Transaction.serializeBlockItem(finalized)).digest('hex');
      log('submission_candidate', { purchaseId: context.purchaseId, hash, explorer: getExplorerTxUrl(network, hash) });
      context.sponsorPhase = 'broadcast_started';
      const clock = performance.now();
      const returned = await delegate.submitTransaction(signed);
      log('node_submission_accepted', { hash: returned, purchaseId: context.purchaseId,
        candidateMatches: hash === returned, tookMs: Math.round(performance.now() - clock) });
      requireCheck(hash === returned, 'Transaction hash mismatch. Reconcile using the node hash.');
      return returned;
    },
    async waitForFinalization(hash, timeout) {
      context.sponsorPhase = 'finality_check';
      const clock = performance.now();
      const result = await delegate.waitForFinalization(hash, timeout);
      const independent = await summarizeFinalized(node, hash, roles, context);
      log('node_finalization', { ...independent, tookMs: Math.round(performance.now() - clock) });
      requireCheck(independent.successful === true, 'Finalized transfer did not match the approved purchase.');
      context.finalizedHash = hash;
      return result;
    },
  };
}
function readAttempt() {
  try {
    return readFileSync(attemptFile, 'utf8').trim().split('\n').filter(Boolean).map(line => JSON.parse(line));
  } catch {
    throw new ProbeError('Could not read the local payment attempt file.');
  }
}
async function reconcile() {
  const events = readAttempt();
  const attempt = events.find(event => event.event === 'attempt_opened' && event.purchaseId === purchaseId);
  const candidate = events.find(event => event.event === 'submission_candidate' && event.purchaseId === purchaseId);
  requireCheck(attempt && /^[0-9a-f]{64}$/.test(candidate?.hash ?? ''), 'No recorded submission candidate to look up.');
  const accepted = events.find(event => event.event === 'node_submission_accepted'
    && event.purchaseId === attempt.purchaseId);
  const hash = accepted?.hash ?? candidate.hash;
  requireCheck(/^[a-f0-9]{64}$/.test(hash), 'Invalid reconciliation hash.');
  const node = chain();
  await verifyNetwork(node);
  phase = 'transaction reconciliation';
  try {
    const finalized = await summarizeFinalized(node, hash, parseRoles());
    record('reconciliation', { purchaseId: attempt.purchaseId, ...finalized });
    if (!finalized.successful) return;
    const app = express();
    const auth = 'Bearer ' + randomBytes(32).toString('hex');
    const route = '/v1/purchases/' + purchaseId + '/report';
    app.get(route, (req, res) => {
      if (req.headers.authorization !== auth) return res.status(401).end();
      return res.json({ purchaseId, quoteId: attempt.binding.quoteId, transaction: hash, report: reportContent });
    });
    const resource = (await listen(app)) + route;
    const anonymous = await fetch(resource, { signal: AbortSignal.timeout(8_000) });
    requireCheck(anonymous.status === 401, 'Recovered resource must require authentication.');
    await anonymous.body?.cancel();
    const response = await fetch(resource, { headers: { Authorization: auth }, signal: AbortSignal.timeout(8_000) });
    const report = await response.json();
    requireCheck(response.status === 200 && report.purchaseId === purchaseId && report.transaction === hash
      && report.quoteId === attempt.binding.quoteId, 'Recovered report did not match the settled purchase.');
    evidenceEnabled = true;
    record('recovered_delivery', { purchaseId, quoteId: report.quoteId, hash, status: response.status });
  } catch (error) {
    if (error.code !== 5 && error.code !== 'NOT_FOUND') throw error;
    record('reconciliation', { purchaseId: attempt.purchaseId, hash, status: 'not_observed', explorer: getExplorerTxUrl(network, hash) });
  }
}

async function main() {
  requireCheck(['dry', 'check', 'paid', 'reconcile'].includes(mode), 'Choose dry, check, paid or reconcile.');
  if (mode === 'reconcile') return reconcile();
  const roles = dry ? dryRoles : parseRoles();
  const node = dry ? null : chain();
  if (!dry) await checkAccounts(node, roles);
  if (mode === 'check') return record('read_only_pass', { transferSubmitted: false });

  const context = { purchaseId, armed: false, deliveries: 0, auth: 'Bearer ' + randomBytes(32).toString('hex') };
  phase = 'local servers';
  if (!dry) requireCheck(process.env.TRUSTMESH_PAY_APPROVAL === approval, 'Explicit local approval is required.');
  const signer = dry ? { getAddress: () => roles.sponsor, getNetwork: () => network } : safeSponsor(node, roles, context);
  await startProvider(signer, roles, context);
  const challenge = await unpaidChallenge(roles, context);
  if (dry) {
    await unpaidChallenge(roles, context);
    const anonymous = await fetch(context.resourceUrl, { signal: AbortSignal.timeout(8_000) });
    requireCheck(anonymous.status === 401, 'The protected fixture accepted an unauthenticated request.');
    await anonymous.body?.cancel();
    requireCheck(context.deliveries === 0, 'An unpaid request reached delivery.');
    return record('dry_pass', { unpaidChallenges: 2, deliveries: 0, transferSubmitted: false });
  }

  phase = 'owner policy and fresh provider identity';
  context.expiresAt = Math.floor(Date.now() / 1_000) + 115;
  const { TRUSTMESH_BUYER_SIGN_KEY, TRUSTMESH_SPONSOR_SIGN_KEY, ...policyEnvironment } = process.env;
  const policy = spawnSync(process.env.TRUSTMESH_PYTHON, ['-m', 'trustmesh.stage03_gate'], {
    cwd: resolve(import.meta.dirname, '../..'), encoding: 'utf8', timeout: 26_000, env: policyEnvironment,
    input: JSON.stringify({ purchaseId, buyer: roles.buyer, sponsor: roles.sponsor,
      expiresAt: context.expiresAt, feeLimit: Number(feeLimit), fixtureUrl: context.resourceUrl, challenge }),
  });
  if (policy.status !== 0) {
    console.error(policy.stderr?.trim() || 'Could not run the owner policy check.');
    throw new ProbeError('Owner policy or provider check failed before buyer signing.');
  }
  const binding = JSON.parse(policy.stdout);
  requireCheck(context.expiresAt - Math.floor(Date.now() / 1_000) >= 60, 'Too little time remains for the approved challenge.');
  context.quoteId = binding.quoteId;
  phase = 'single-attempt evidence';
  mkdirSync(runtimeDir, { recursive: true });
  try {
    closeSync(openSync(attemptFile, 'wx', 0o600));
  } catch (error) {
    if (error.code === 'EEXIST') throw new ProbeError('A payment attempt already exists. Run reconcile before taking any further action.');
    throw error;
  }
  evidenceEnabled = true;
  record('attempt_opened', { network, roles, purchaseId: context.purchaseId, terms: challenge.accepts[0], resource: context.resourceUrl,
    binding, feeLimitMicroCCD: feeLimit.toString(), quoteExpiresAt: context.expiresAt });
  phase = 'buyer signing';
  const buyer = new x402Client()
    .setSpendControls({ allowedAssets: [{ network, asset: 'CCD', maxAmountPerPayment: amount }] })
    .register(network, new ClientScheme({
      accountAddress: AccountAddress.fromBase58(roles.buyer), signer: basicSigner('buyer'),
    }, { grpcUrl: host + ':' + port, useTls: true }));
  const payload = await buyer.createPaymentPayload(challenge);
  context.armed = true;
  phase = 'paid HTTP request';
  const response = await fetch(context.resourceUrl, {
    headers: { Authorization: context.auth, 'PAYMENT-SIGNATURE': encodePaymentSignatureHeader(payload) },
    redirect: 'error', signal: AbortSignal.timeout(95000),
  });
  record('paid_http', { purchaseId: context.purchaseId, status: response.status });
  requireCheck(response.status === 200, 'Paid HTTP request did not return 200. Check the local evidence before any further payment.');
  const settlement = decodePaymentResponseHeader(response.headers.get('payment-response'));
  const report = await response.json();
  requireCheck(settlement.success && settlement.network === network && settlement.payer === roles.buyer
    && settlement.transaction === context.finalizedHash && report.purchaseId === context.purchaseId
    && report.quoteId === context.quoteId && report.transaction === context.finalizedHash
    && report.report === reportContent && context.deliveries === 1, 'Settlement receipt or delivered report did not match the purchase.');
  record('paid_pass', { purchaseId: context.purchaseId, quoteId: context.quoteId, hash: context.finalizedHash, explorer: getExplorerTxUrl(network, context.finalizedHash), deliveries: context.deliveries });
}

if (process.argv[1] && resolve(process.argv[1]) === fileURLToPath(import.meta.url)) await run();

async function run() {
  const watchdog = setTimeout(() => {
    console.error('Probe deadline reached. Phase: ' + phase + '. Review the attempt file before any further payment.');
    process.exit(2);
  }, 125000).unref();

  try {
    await main();
  } catch (error) {
    console.error('Probe stopped at ' + phase + ': ' + (error instanceof ProbeError ? error.message : 'an SDK or transport operation failed.'));
    process.exitCode = 1;
  } finally {
    clearTimeout(watchdog);
    for (const server of servers) {
      server.close();
      server.closeAllConnections();
    }
  }
}
