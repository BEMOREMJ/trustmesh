// Offline fixture only. No RPC client, wallet keys, or broadcast code.
import { createPrivateKey, createPublicKey } from 'node:crypto';
import { readFileSync } from 'node:fs';
import { AccountAddress, CcdAmount, SequenceNumber, TransactionExpiry, buildBasicAccountSigner } from '@concordium/web-sdk';
import { AccountTransactionV1, Transaction } from '@concordium/web-sdk/transactions';

const input = JSON.parse(readFileSync(0, 'utf8'));
const tx = Transaction.transfer({
  toAddress: AccountAddress.fromBase58(input.payee),
  amount: CcdAmount.fromMicroCcd(BigInt(input.amount)),
}).addMetadata({
  sender: AccountAddress.fromBase58(input.sender),
  nonce: SequenceNumber.create(BigInt(input.nonce)),
  expiry: TransactionExpiry.fromEpochSeconds(input.expiry),
}).addMultiSig(1n).addSponsor(AccountAddress.fromBase58(input.sponsor)).build();

const bytes = value => Buffer.from(value).toString('hex');
const body = value => bytes(AccountTransactionV1.signDigest(Transaction.preFinalized(value)));
const result = { body: body(tx), energy: Number(Transaction.getEnergyCost(tx).value) };

function fixtureCredentials(seed, address) {
  const key = createPrivateKey({
    key: Buffer.from('302e020100300506032b657004220420' + seed, 'hex'),
    format: 'der', type: 'pkcs8',
  });
  const verifyKey = Buffer.from(createPublicKey(key).export({format: 'jwk'}).x, 'base64url');
  return {
    accountAddress: AccountAddress.fromBase58(address),
    accountThreshold: 1,
    accountCredentials: {0: {value: {contents: {
      credentialPublicKeys: {threshold: 1, keys: {0: {verifyKey}}},
    }}}},
  };
}

if (input.finalize_fixture === true) {
  const sponsorSeed = '02'.repeat(32);
  const buyerSeed = '01'.repeat(32);
  const sponsored = await Transaction.sponsor(tx, buildBasicAccountSigner(sponsorSeed));
  const signed = await Transaction.sign(sponsored, buildBasicAccountSigner(buyerSeed));
  if (body(signed) !== result.body ||
      !await Transaction.verifySignature(signed, signed.signatures.sponsor, fixtureCredentials(sponsorSeed, input.sponsor)) ||
      !await Transaction.verifySignature(signed, signed.signatures.sender, fixtureCredentials(buyerSeed, input.sender))) {
    throw new Error('Offline fixture signatures did not verify');
  }
  result.fixture_hash = bytes(Transaction.getAccountTransactionHash(Transaction.finalize(signed)));
}
process.stdout.write(JSON.stringify(result));
