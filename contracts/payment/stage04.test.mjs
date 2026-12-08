import assert from 'node:assert/strict';
import { createPrivateKey, createPublicKey } from 'node:crypto';
import test from 'node:test';
import { AccountAddress, BlockHash, CcdAmount, SequenceNumber, buildBasicAccountSigner } from '@concordium/web-sdk';
import { CONCORDIUM_TESTNET_CAIP2 as network } from '@x402/concordium';
import { ExactConcordiumScheme as FacilitatorScheme } from '@x402/concordium/exact/facilitator';
import { x402Facilitator } from '@x402/core/facilitator';
import { safeSponsor, verifySponsoredTransaction } from './stage03.mjs';
import { LocalExactClient } from './stage04.mjs';

const sender = '3HA8HjQA6txkABZK5m7CegcafdsuhKm2E5WbPQeBhDiyAhinuN';
const feePayer = '3GQAw764c7QCNcQrZLRLPb4ShozoMan5Lh7yCmMw2y9f76ajbT';
const requirements = {
  network,
  scheme: 'exact',
  asset: 'CCD',
  amount: '100000',
  payTo: '3J3EkuncTnNJeFZzcyCvuPZhS2QH1dCvDpA3b3P5Su381Eay9Y',
  maxTimeoutSeconds: 33,
  extra: { feePayer, paymentFlow: 'upfront' },
};

function accountInfo(seed) {
  const key = createPrivateKey({
    key: Buffer.from('302e020100300506032b657004220420' + seed, 'hex'),
    format: 'der', type: 'pkcs8',
  });
  const verifyKey = Buffer.from(createPublicKey(key).export({ format: 'jwk' }).x, 'base64url');
  const balance = CcdAmount.fromMicroCcd(20_000_000n);
  return {
    accountAmount: balance,
    accountAvailableBalance: balance,
    accountNonce: SequenceNumber.create(4n),
    accountThreshold: 1,
    accountCredentials: { 0: { value: { contents: {
      credentialPublicKeys: { threshold: 1, keys: { 0: { verifyKey } } },
    } } } },
  };
}

test('the Exact SDK uses the supplied nonce reader and sponsors the payment locally', async (t) => {
  let reads = 0;
  const buyerSeed = '01'.repeat(32);
  const sponsorSeed = '02'.repeat(32);
  const client = new LocalExactClient({
    accountAddress: AccountAddress.fromBase58(sender),
    signer: buildBasicAccountSigner(buyerSeed),
  }, {
    async getNextAccountNonce(address) {
      assert.equal(address.toString(), sender);
      reads++;
      return { nonce: SequenceNumber.create(4n) };
    },
  });
  const result = await client.createPaymentPayload(2, requirements);
  assert.equal(reads, 1);
  assert.equal(result.payload.signedTransaction.header.sender, sender);
  assert.equal(String(result.payload.signedTransaction.header.nonce), '4');

  const keyName = 'TRUSTMESH_SPONSOR_SIGN_KEY';
  const previous = process.env[keyName];
  t.after(() => {
    if (previous === undefined) delete process.env[keyName];
    else process.env[keyName] = previous;
  });
  process.env[keyName] = sponsorSeed;
  const block = BlockHash.fromHexString('4221332d34e1694168c2a0c0b3fd0f273809612cb13d000d5c2e00e85f50f796');
  const phases = [];
  const context = { expiresAt: Math.floor(Date.now() / 1000) + 60, log: event => phases.push(event) };
  const node = {
    async getConsensusStatus() { return { bestBlock: block, genesisBlock: block }; },
    async getBlockChainParameters() {
      return { euroPerEnergy: { numerator: 1n, denominator: 1n },
        microGTUPerEuro: { numerator: 10000n, denominator: 1n } };
    },
    async getAccountInfo(address) {
      return accountInfo(address.toString() === sender ? buyerSeed : sponsorSeed);
    },
    async *getBlockPendingUpdates() {},
  };
  const roles = { buyer: sender, sponsor: feePayer, provider: requirements.payTo };
  const sponsorSigner = safeSponsor(node, roles, context);
  const facilitator = new x402Facilitator().register(network, new FacilitatorScheme({ signer: sponsorSigner }));
  const verification = await facilitator.verify({ ...result, accepted: requirements }, requirements);
  assert.equal(verification.isValid, true, JSON.stringify(verification));
  assert.equal(verification.payer, sender);
  const sponsored = await sponsorSigner.addSponsorSignature(result.payload.signedTransaction);
  await verifySponsoredTransaction(node, roles, context, sponsored);
  // A browser flow providing sponsorship before the buyer signs cannot enter Exact here.
  const sponsorOnly = { ...sponsored, signatures: { sponsor: sponsored.signatures.sponsor } };
  const sponsorFirst = await facilitator.verify({
    ...result, accepted: requirements, payload: { signedTransaction: sponsorOnly },
  }, requirements);
  assert.equal(sponsorFirst.isValid, false);
  assert.equal(sponsorFirst.invalidReason, 'missing_sender_signature');
  assert.equal(context.sponsorPhase, 'sponsor_signature_verification');
  assert.deepEqual(phases, ['sponsor_fee_guard', 'sponsor_fee_guard', 'sponsor_signature_check']);
});
