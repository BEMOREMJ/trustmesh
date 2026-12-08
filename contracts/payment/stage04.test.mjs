import assert from 'node:assert/strict';
import test from 'node:test';
import { AccountAddress, BlockHash, CcdAmount, SequenceNumber, buildBasicAccountSigner } from '@concordium/web-sdk';
import { CONCORDIUM_TESTNET_CAIP2 as network } from '@x402/concordium';
import { safeSponsor } from './stage03.mjs';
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

test('the Exact SDK uses the supplied nonce reader and sponsors the payment locally', async (t) => {
  let reads = 0;
  const client = new LocalExactClient({
    accountAddress: AccountAddress.fromBase58(sender),
    signer: buildBasicAccountSigner('01'.repeat(32)),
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
  process.env[keyName] = '02'.repeat(32);
  const block = BlockHash.fromHexString('4221332d34e1694168c2a0c0b3fd0f273809612cb13d000d5c2e00e85f50f796');
  const phases = [];
  const context = { expiresAt: Math.floor(Date.now() / 1000) + 60, log: event => phases.push(event) };
  const sponsorSigner = safeSponsor({
    async getConsensusStatus() { return { bestBlock: block, genesisBlock: block }; },
    async getBlockChainParameters() {
      return { euroPerEnergy: { numerator: 1n, denominator: 1n },
        microGTUPerEuro: { numerator: 10000n, denominator: 1n } };
    },
    async getAccountInfo() { return { accountAvailableBalance: CcdAmount.fromMicroCcd(20000000n) }; },
    async *getBlockPendingUpdates() {},
  }, { buyer: sender, sponsor: feePayer, provider: requirements.payTo }, context);
  const sponsored = await sponsorSigner.addSponsorSignature(result.payload.signedTransaction);
  assert.ok(sponsored);
  assert.equal(context.sponsorPhase, 'sponsor_signature_added');
  assert.deepEqual(phases, ['sponsor_fee_guard']);
});
