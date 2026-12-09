import { createPrivateKey, createPublicKey } from 'node:crypto';
import assert from 'node:assert/strict';
import { test } from 'node:test';
import { AccountAddress } from '@concordium/web-sdk';
import { AccountTransactionV1, Payload, Transaction } from '@concordium/web-sdk/transactions';
import { matchesBody, sign, unsignedTransfer } from './judge-checkout.mjs';

const terms = {
  buyer: '3HA8HjQA6txkABZK5m7CegcafdsuhKm2E5WbPQeBhDiyAhinuN',
  sponsor: '3GQAw764c7QCNcQrZLRLPb4ShozoMan5Lh7yCmMw2y9f76ajbT',
  payee: '3J3EkuncTnNJeFZzcyCvuPZhS2QH1dCvDpA3b3P5Su381Eay9Y',
  nonce: '1', expiry: 1800000000, amount: 100000,
};
const tx = unsignedTransfer(terms);
const unsigned = Transaction.preFinalized(tx);
const address = value => ({ value: AccountAddress.toBuffer(AccountAddress.fromBase58(value)) });
const wrap = value => ({ value });

test('finalized raw items must match the authorized header and payload', () => {
  const header = {
    sender: address(terms.buyer), sponsor: address(terms.sponsor), sequenceNumber: wrap(1n),
    energyAmount: wrap(unsigned.header.energyAmount.value), expiry: wrap(BigInt(terms.expiry)),
  };
  const item = (body, overrides) => ({ blockItem: {
    oneofKind: 'accountTransactionV1', accountTransactionV1: {
      header: { ...header, ...overrides }, payload: { payload: body },
    },
  } });
  const transfer = { oneofKind: 'transfer', transfer: {
    receiver: address(terms.payee), amount: wrap(100000n),
  } };
  assert.equal(matchesBody(item(transfer), tx), true);
  assert.equal(matchesBody(item({oneofKind: 'rawPayload', rawPayload: Payload.serialize(unsigned.payload)}), tx), true);
  assert.equal(matchesBody(item(transfer, {sequenceNumber: wrap(2n)}), tx), false);
  assert.equal(matchesBody(item(transfer, {expiry: wrap(BigInt(terms.expiry - 1))}), tx), false);
  assert.equal(matchesBody(item(transfer, {energyAmount: wrap(1n)}), tx), false);
  assert.equal(matchesBody(item(transfer, {sponsor: header.sender}), tx), false);
  assert.equal(matchesBody(item({...transfer, transfer: {...transfer.transfer, amount: wrap(1n)}}), tx), false);
});

test('browser decodes sponsor-only payload and the pinned signer rejects a mismatched key', async () => {
  const seed = '02'.repeat(32);
  const key = createPrivateKey({
    key: Buffer.from('302e020100300506032b657004220420' + seed, 'hex'),
    format: 'der', type: 'pkcs8',
  });
  const sponsor_key = Buffer.from(createPublicKey(key).export({format: 'jwk'}).x, 'base64url').toString('hex');
  const body = Buffer.from(AccountTransactionV1.signDigest(unsigned)).toString('hex');
  const signed = await sign({ ...terms, seed, sponsor_key, body });
  const parsed = Transaction.signableFromJSON(JSON.parse(JSON.stringify(signed)));
  assert.deepEqual(parsed.signatures.sender, {});
  assert.match(parsed.signatures.sponsor[0][0], /^[a-f0-9]{128}$/);
  assert.equal(parsed.payload.amount.microCcdAmount, 100000n);
  assert.equal(parsed.header.expiry.expiryEpochSeconds, BigInt(terms.expiry));
  assert.equal(parsed.header.sponsor.account.toString(), terms.sponsor);
  await assert.rejects(sign({ ...terms, seed, sponsor_key: '03'.repeat(32), body }));
  await assert.rejects(sign({ ...terms, seed, sponsor_key, body: '03'.repeat(32) }));
});
