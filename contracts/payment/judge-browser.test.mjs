import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { test } from 'node:test';
import { createContext, runInContext } from 'node:vm';
import { buildBasicAccountSigner } from '@concordium/web-sdk';
import { Transaction } from '@concordium/web-sdk/transactions';
import { unsignedTransfer } from './judge-checkout.mjs';

const browserSdk = readFileSync(new URL('./node_modules/@concordium/web-sdk/lib/min/concordium.web.min.js', import.meta.url), 'utf8');
const checkout = readFileSync(new URL('../../trustmesh/console_web/assets/judge.js', import.meta.url), 'utf8');
const buyer = '3HA8HjQA6txkABZK5m7CegcafdsuhKm2E5WbPQeBhDiyAhinuN';
const sponsor = '3GQAw764c7QCNcQrZLRLPb4ShozoMan5Lh7yCmMw2y9f76ajbT';
const payee = '3J3EkuncTnNJeFZzcyCvuPZhS2QH1dCvDpA3b3P5Su381Eay9Y';
const genesis = '4221332d34e1694168c2a0c0b3fd0f273809612cb13d000d5c2e00e85f50f796';
const hash = '1a'.repeat(32);

test('sponsored payment reaches the wallet prompt with the connected Base58 account', async () => {
  const expiry = Math.floor(Date.now() / 1000) + 120;
  const tx = unsignedTransfer({ buyer, sponsor, payee, expiry, nonce: '1', amount: 100000 });
  const signed = await Transaction.sponsor(tx, buildBasicAccountSigner('02'.repeat(32)));
  const quote = { buyer, sponsor, payee, expiry, price_microccd: 100000, quote_sha256: '0a'.repeat(32) };
  const authorized = { ...quote, state: 'pending', authorization: JSON.parse(Transaction.toJSONString(signed)) };
  const calls = [];
  let authorizationAttempts = 0;
  const wallet = {
    getSelectedChain: async () => genesis,
    async sendSponsoredTransaction(address, transaction) {
      // The extension checks the supplied address against the site's string allowlist before opening its popup.
      if (![buyer].includes(address)) throw new Error('Site is not whitelisted');
      assert.equal(transaction.header.sender.toString(), buyer);
      assert.equal(transaction.signatures.sponsor[0][0], signed.signatures.sponsor[0][0]);
      calls.push('wallet approval');
      return hash.toUpperCase();
    },
  };
  const element = { addEventListener() {}, replaceChildren() {} };
  const context = createContext({
    TextDecoder, TextEncoder, URL, URLSearchParams, WebAssembly, crypto, setTimeout, clearTimeout,
    document: { getElementById: () => element },
    fixture: { buyer, wallet, quote },
    async fetch(path, { body }) {
      if (path === '/judge-api/authorize') {
        assert.deepEqual(JSON.parse(body), { quote_sha256: quote.quote_sha256 });
        authorizationAttempts += 1;
        if (authorizationAttempts === 1) {
          return { ok: false, status: 503, json: async () => ({ detail: 'Testnet is temporarily unavailable. Try again.' }) };
        }
        return { ok: true, json: async () => authorized };
      }
      assert.equal(path, '/judge-api/recover');
      assert.deepEqual(JSON.parse(body), { tx_hash: hash });
      calls.push('receipt recovery');
      return { ok: true, json: async () => ({ ...quote, state: 'pending' }) };
    },
  });
  context.self = context;
  context.window = context;
  runInContext(browserSdk, context);
  runInContext(checkout, context);
  runInContext('wallet = fixture.wallet; account = fixture.buyer; item = fixture.quote', context);
  await assert.rejects(runInContext('approve()', context), /Click Approve quote and open wallet again/);
  assert.deepEqual(calls, []);
  await runInContext('approve()', context);
  assert.equal(authorizationAttempts, 2);
  assert.deepEqual(calls, ['wallet approval', 'receipt recovery']);
});
