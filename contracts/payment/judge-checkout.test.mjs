import { createPrivateKey, createPublicKey } from 'node:crypto';
import assert from 'node:assert/strict';
import { test } from 'node:test';
import { AccountAddress, buildBasicAccountSigner, signMessage } from '@concordium/web-sdk';
import { AccountTransactionV1, Payload, Transaction } from '@concordium/web-sdk/transactions';
import { matchesBody, observedFeeUpperEstimate, sign, unsignedTransfer, verifyWallet } from './judge-checkout.mjs';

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

const rate = (numerator, denominator = 1n) => ({ numerator, denominator });
const view = (eur, ccd, pending = []) => ({
  params: { euroPerEnergy: eur, microGTUPerEuro: ccd }, pending,
});
const update = (kind, value, at) => ({
  effectiveTime: wrap(at),
  effect: { oneofKind: kind, [kind]: wrap(value) },
});

test('fee estimate includes observed rate increases through the signed expiry', () => {
  const energy = unsigned.header.energyAmount.value;
  const expiry = 1800000000n;
  assert.equal(energy, 635n);
  const finalized = view(rate(1n, 100n), rate(1000n), [
    update('euroPerEnergy', rate(2n, 100n), expiry),
    update('microCcdPerEuro', rate(5000n), expiry + 1n),
  ]);
  const best = view(rate(1n, 100n), rate(1500n), [
    update('microCcdPerEuro', rate(2000n), expiry - 1n),
  ]);
  assert.equal(observedFeeUpperEstimate(energy, expiry, [finalized, best]), 25_400n);
  assert.equal(observedFeeUpperEstimate(energy, expiry, [view(rate(1n, 3n), rate(1n))]), 212n);
});

test('fee estimate rejects incomplete rate evidence and protocol changes through expiry', () => {
  const expiry = 1800000000n;
  const good = (...pending) => view(rate(1n, 100n), rate(1000n), pending);
  const estimate = (...views) => observedFeeUpperEstimate(635n, expiry, views);
  assert.equal(estimate(good(update('protocol', {}, expiry))), null);
  assert.equal(estimate(good(update('protocol', {}, expiry + 1n))), 6350n);
  assert.equal(estimate(good(update(undefined, {}, expiry))), null);
  assert.equal(estimate(good(update('microCcdPerEuro', rate(1n, 0n), expiry))), null);
  assert.equal(estimate(good({ effect: { oneofKind: 'euroPerEnergy' } })), null);
  assert.equal(estimate(view(undefined, rate(1n))), null);
});

test('checkout accepts a wallet signature only for the matching account and challenge', async () => {
  const seed = '02'.repeat(32);
  const key = createPrivateKey({
    key: Buffer.from('302e020100300506032b657004220420' + seed, 'hex'),
    format: 'der', type: 'pkcs8',
  });
  const verifyKey = Buffer.from(createPublicKey(key).export({format: 'jwk'}).x, 'base64url').toString('hex');
  const accountAddress = AccountAddress.fromBase58(terms.buyer);
  const node = {
    getAccountInfo: async () => ({
      accountAddress, accountThreshold: 1,
      accountCredentials: { 0: { value: { contents: { credentialPublicKeys: {
        threshold: 1, keys: { 0: { verifyKey } },
      } } } } },
    }),
  };
  const message = 'TrustMesh Testnet checkout\nChallenge: 123';
  const signature = JSON.parse(JSON.stringify(await signMessage(accountAddress, message, buildBasicAccountSigner(seed))));
  const proof = { buyer: terms.buyer, message, signature };
  assert.equal(await verifyWallet(node, null, proof), true);
  assert.equal(await verifyWallet(node, null, { ...proof, message: message + '4' }), false);
  assert.equal(await verifyWallet(node, null, { ...proof, buyer: terms.payee }), false);
});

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
