import assert from 'node:assert/strict';
import test from 'node:test';
import { AccountAddress, BlockHash, CcdAmount, SequenceNumber, TransactionExpiry } from '@concordium/web-sdk';
import { Transaction } from '@concordium/web-sdk/transactions';
import { verifyFee } from './stage03.mjs';

const roles = {
  buyer: '3HA8HjQA6txkABZK5m7CegcafdsuhKm2E5WbPQeBhDiyAhinuN',
  sponsor: '3GQAw764c7QCNcQrZLRLPb4ShozoMan5Lh7yCmMw2y9f76ajbT',
  provider: '3J3EkuncTnNJeFZzcyCvuPZhS2QH1dCvDpA3b3P5Su381Eay9Y',
};
const bestBlock = BlockHash.fromHexString('0'.repeat(64));
const genesisBlock = BlockHash.fromHexString('4221332d34e1694168c2a0c0b3fd0f273809612cb13d000d5c2e00e85f50f796');
const context = { expiresAt: Math.floor(Date.now() / 1_000) + 115 };
const account = { accountAvailableBalance: CcdAmount.fromMicroCcd(20_000_000n) };

function transaction(recipient = roles.provider) {
  return Transaction.toJSON(Transaction.transfer({
    toAddress: AccountAddress.fromBase58(recipient), amount: CcdAmount.fromMicroCcd(100_000n),
  }).addMetadata({
    sender: AccountAddress.fromBase58(roles.buyer), nonce: SequenceNumber.create(1n),
    expiry: TransactionExpiry.fromEpochSeconds(context.expiresAt - 30),
  }).addMultiSig(1n).addSponsor(AccountAddress.fromBase58(roles.sponsor)).build());
}

function node(rate, pending = false) {
  return {
    async getConsensusStatus() { return { bestBlock, genesisBlock }; },
    async getBlockChainParameters() {
      return { euroPerEnergy: { numerator: 1n, denominator: 1n },
        microGTUPerEuro: { numerator: rate, denominator: 1n } };
    },
    async getAccountInfo() { return account; },
    async *getBlockPendingUpdates() { if (pending) yield {}; },
  };
}

test('matches the approved native transfer and accepts a fee below the cap', async () => {
  assert.equal(await verifyFee(node(10_755n), roles, context, transaction()), account);
});

test('rejects a fee above the cap, pending updates and different recipient', async () => {
  await assert.rejects(verifyFee(node(12_000n), roles, context, transaction()), /fee exceeds/);
  await assert.rejects(verifyFee(node(10_755n, true), roles, context, transaction()), /chain parameter update/);
  await assert.rejects(verifyFee(node(10_755n), roles, context, transaction(roles.buyer)), /authorized terms/);
});
