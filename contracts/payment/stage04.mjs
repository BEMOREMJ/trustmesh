import { createHash } from 'node:crypto';
import { appendFileSync, closeSync, openSync, readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { AccountAddress } from '@concordium/web-sdk';
import { CONCORDIUM_TESTNET_CAIP2 as network } from '@x402/concordium';
import { ExactConcordiumScheme as ClientScheme } from '@x402/concordium/exact/client';
import { ExactConcordiumScheme as FacilitatorScheme } from '@x402/concordium/exact/facilitator';
import { x402Client } from '@x402/core/client';
import { x402Facilitator } from '@x402/core/facilitator';
import { decodePaymentRequiredHeader, encodePaymentSignatureHeader } from '@x402/core/http';
import { basicSigner, chain, checkAccounts, safeSponsor, verifySponsoredTransaction } from './stage03.mjs';

const providerOrigin = 'https://trustmesh-provider-testnet.onrender.com';
const recipient = '3J3EkuncTnNJeFZzcyCvuPZhS2QH1dCvDpA3b3P5Su381Eay9Y';
const payer = '3HA8HjQA6txkABZK5m7CegcafdsuhKm2E5WbPQeBhDiyAhinuN';
const sponsor = '3GQAw764c7QCNcQrZLRLPb4ShozoMan5Lh7yCmMw2y9f76ajbT';
const amount = '100000';
const time = () => Math.floor(Date.now() / 1_000);

export class LocalExactClient extends ClientScheme {
  constructor(signer, node) {
    super(signer);
    this.node = node;
  }

  createGrpcClient() {
    return this.node;
  }
}

function requireValue(condition) {
  if (!condition) throw new Error('Purchase terms or payment state differ from the local authorization.');
}

async function verifyBuyer(facilitator, payload, terms, log) {
  const verification = await facilitator.verify(payload, terms);
  log('exact_verify', { valid: verification.isValid });
  requireValue(verification.isValid && verification.payer === payer);
}

async function run(diagnoseOnly) {
  const { journal, request, header, a2aRequestId } = JSON.parse(readFileSync(0, 'utf8'));
  const { quote, sponsor_policy: fee, expires_at: deadline } = request;
  const purchaseId = quote.intent.purchase_id;
  const resource = providerOrigin + '/v1/purchases/' + purchaseId + '/report';
  const token = process.env.TRUSTMESH_PROVIDER_TOKEN;
  delete process.env.TRUSTMESH_PROVIDER_TOKEN;
  requireValue((diagnoseOnly ? journal === undefined && token === undefined
    : typeof journal === 'string' && typeof token === 'string' && token.length > 0)
    && /^[0-9a-f-]{36}$/.test(purchaseId)
    && quote.resource === resource && quote.network === network && quote.recipient === recipient
    && quote.sponsor === sponsor && fee.sponsor === sponsor && request.expected_payer === payer
    && quote.intent.buyer === payer && quote.asset === 'CCD' && quote.price_microccd === Number(amount)
    && Number.isSafeInteger(fee.max_fee_microccd) && fee.max_fee_microccd > 0
    && Number.isSafeInteger(deadline) && deadline <= quote.expiry);
  const challenge = decodePaymentRequiredHeader(header);
  const terms = challenge.accepts?.[0];
  requireValue(challenge.x402Version === 2 && challenge.resource?.url === resource
    && challenge.accepts.length === 1 && terms.network === network && terms.scheme === 'exact'
    && terms.payTo === recipient && terms.asset === 'CCD' && terms.amount === amount
    && terms.extra?.feePayer === sponsor && terms.extra.paymentFlow === 'upfront'
    && Number.isInteger(terms.maxTimeoutSeconds) && terms.maxTimeoutSeconds > 0 && terms.maxTimeoutSeconds <= 60);

  const roles = { buyer: payer, sponsor, provider: recipient };
  const node = chain();
  await checkAccounts(node, roles);
  requireValue(time() + terms.maxTimeoutSeconds <= deadline);

  // Only the funded flow opens an exclusive attempt journal.
  if (!diagnoseOnly) closeSync(openSync(journal, 'wx', 0o600));
  const log = (event, fields) => {
    const line = JSON.stringify({ event, atUtc: new Date().toISOString(), purchaseId, ...fields });
    if (diagnoseOnly) console.log(line);
    else appendFileSync(journal, line + '\n', { flush: true });
  };
  log(diagnoseOnly ? 'diagnostic_started' : 'attempt_opened', { attemptId: request.attempt_id, a2aRequestId,
    quoteId: quote.quote_id, quoteSha256: request.quote_sha256,
    identityBlock: request.provider.finalized_block, resource, terms, feeCap: fee.max_fee_microccd });
  const context = { purchaseId, expiresAt: deadline, amount, feeLimit: BigInt(fee.max_fee_microccd), log, armed: false };
  let phase = 'configure_buyer_signer';
  let payload;
  try {
    const buyer = new x402Client()
      .setSpendControls({ allowedAssets: [{ network, asset: 'CCD', maxAmountPerPayment: amount }] })
      .register(network, new LocalExactClient({
        accountAddress: AccountAddress.fromBase58(payer), signer: basicSigner('buyer'),
      }, node));
    phase = 'create_payment_payload';
    log('buyer_payload_started', {});
    payload = await buyer.createPaymentPayload(challenge);
    phase = 'encode_payment_payload';
    const signature = encodePaymentSignatureHeader(payload);
    log('buyer_payload_created', {});
    if (diagnoseOnly) {
      phase = 'verify_buyer_signature';
      const signer = safeSponsor(node, roles, context);
      const facilitator = new x402Facilitator().register(network, new FacilitatorScheme({ signer }));
      await verifyBuyer(facilitator, payload, terms, log);
      phase = 'add_and_verify_sponsor_signature';
      const sponsored = await signer.addSponsorSignature(payload.payload.signedTransaction);
      await verifySponsoredTransaction(node, roles, context, sponsored);
      log('diagnostic_complete', { submitted: false, signed_payload_sent: false });
      return;
    }
    const payloadSha256 = createHash('sha256').update(Buffer.from(signature, 'base64')).digest('hex');
    phase = 'reserve_provider_payload';
    requireValue(time() < deadline);
    const bound = await fetch(resource, {
      headers: { Authorization: 'Bearer ' + token, 'PAYMENT-SIGNATURE': signature },
      redirect: 'error', signal: AbortSignal.timeout(8_000),
    });
    log('provider_reservation_response', { status: bound.status });
    requireValue(bound.status === 202 && (await bound.json()).payload_sha256 === payloadSha256);
    log('provider_payload_reserved', { payloadSha256 });
  } catch (error) {
    log(diagnoseOnly ? 'diagnostic_failed' : 'buyer_prepare_failed', {
      phase: context.sponsorPhase ?? phase, grpcCode: Number.isInteger(error?.code) ? error.code : undefined,
    });
    throw error;
  }
  requireValue(time() < deadline);

  // The official facilitator runs inside the owner's process and has no network listener.
  const signer = safeSponsor(node, roles, context);
  const facilitator = new x402Facilitator().register(network, new FacilitatorScheme({
    signer, requireFinalization: true, finalizationTimeoutMs: 60_000,
  }));
  await verifyBuyer(facilitator, payload, terms, log);
  context.armed = true;
  context.sponsorPhase = 'facilitator_verification';
  let result;
  try {
    result = await facilitator.settle(payload, terms);
  } catch (error) {
    log('facilitator_failed', { phase: context.sponsorPhase });
    throw error;
  }
  if (!result.success) {
    log('facilitator_failed', { phase: context.sponsorPhase });
  }
  requireValue(result.success && result.payer === payer && result.network === network
    && result.transaction === context.finalizedHash);
  log('facilitator_settle', { success: true, hash: result.transaction });
}

if (process.argv[1] && resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  const cliArgs = process.argv.slice(2);
  const diagnoseOnly = cliArgs.length === 1 && cliArgs[0] === '--diagnose-only';
  const watchdog = setTimeout(() => process.exit(2), 110_000).unref();
  try {
    requireValue(!cliArgs.length || diagnoseOnly);
    await run(diagnoseOnly);
  } catch {
    console.error(diagnoseOnly ? 'The local Stage 04 diagnostic stopped without submission.'
      : 'The local Stage 04 signer stopped. Reconcile the recorded attempt before taking further action.');
    process.exitCode = 1;
  } finally {
    clearTimeout(watchdog);
  }
}
