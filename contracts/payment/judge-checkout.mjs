import { readFileSync } from 'node:fs';
import {
  AccountAddress, BlockHash, CcdAmount, SequenceNumber, TransactionExpiry, TransactionHash,
  buildBasicAccountSigner, convertEnergyToMicroCcd,
  verifyMessageSignature,
} from '@concordium/web-sdk';
import { ConcordiumGRPCNodeClient, credentials } from '@concordium/web-sdk/nodejs';
import { AccountTransactionV1, Payload, Transaction } from '@concordium/web-sdk/transactions';

const GENESIS = '4221332d34e1694168c2a0c0b3fd0f273809612cb13d000d5c2e00e85f50f796';
const hex = bytes => Buffer.from(bytes).toString('hex');

export function unsignedTransfer(terms) {
  return Transaction.transfer({
    toAddress: AccountAddress.fromBase58(terms.payee),
    amount: CcdAmount.fromMicroCcd(BigInt(terms.amount)),
  }).addMetadata({
    sender: AccountAddress.fromBase58(terms.buyer),
    nonce: SequenceNumber.create(BigInt(terms.nonce)),
    expiry: TransactionExpiry.fromEpochSeconds(terms.expiry),
  }).addSponsor(AccountAddress.fromBase58(terms.sponsor)).build();
}

const bodyDigest = tx => hex(AccountTransactionV1.signDigest(Transaction.preFinalized(tx)));
const feeUnits = amount => amount.microCcdAmount;
const fromProto = address => AccountAddress.fromBuffer(address.value).toString();
const credentialKeys = info => info.accountCredentials[0]?.value?.contents?.credentialPublicKeys;
const supportedAccount = (address, info) => info.accountAddress.toString() === address &&
  info.accountThreshold === 1 && credentialKeys(info)?.threshold === 1 && credentialKeys(info).keys[0];

export function matchesBody(item, tx) {
  if (item.blockItem.oneofKind !== 'accountTransactionV1') return false;
  const { header, payload } = item.blockItem.accountTransactionV1;
  const expected = Transaction.preFinalized(tx);
  if (!header?.sender || !header.sponsor ||
      fromProto(header.sender) !== expected.header.sender.toString() ||
      fromProto(header.sponsor) !== expected.header.sponsor.toString() ||
      header.sequenceNumber?.value !== expected.header.nonce.value ||
      header.energyAmount?.value !== expected.header.energyAmount.value ||
      header.expiry?.value !== expected.header.expiry.expiryEpochSeconds) return false;
  const body = payload?.payload;
  if (body?.oneofKind === 'transfer') {
    return !!body.transfer.receiver &&
      fromProto(body.transfer.receiver) === expected.payload.toAddress.toString() &&
      body.transfer.amount?.value === feeUnits(expected.payload.amount);
  }
  return body?.oneofKind === 'rawPayload' &&
    hex(body.rawPayload) === hex(Payload.serialize(expected.payload));
}

async function estimate(node, scope, terms) {
  const block = scope.lastFinalizedBlock;
  const buyer = AccountAddress.fromBase58(terms.buyer);
  const sponsor = AccountAddress.fromBase58(terms.sponsor);
  const [params, buyerInfo, sponsorInfo, next] = await Promise.all([
    node.getBlockChainParameters(block), node.getAccountInfo(buyer, block),
    node.getAccountInfo(sponsor, block), node.getNextAccountNonce(buyer),
  ]);
  if (!supportedAccount(terms.buyer, buyerInfo) || !supportedAccount(terms.sponsor, sponsorInfo)) {
    return { problem: 'wallet_shape' };
  }
  if (!next.allFinal || next.nonce.value !== buyerInfo.accountNonce.value) {
    return { problem: 'buyer_pending' };
  }
  const nonce = next.nonce.value.toString();
  const tx = unsignedTransfer({ ...terms, nonce });
  const fee = feeUnits(convertEnergyToMicroCcd(Transaction.getEnergyCost(tx), params));
  if (fee > BigInt(terms.fee_limit)) return { problem: 'fee_threshold' };
  if (feeUnits(buyerInfo.accountAvailableBalance) < BigInt(terms.amount) ||
      feeUnits(sponsorInfo.accountAvailableBalance) < fee) return { problem: 'balance' };
  return {
    nonce, body: bodyDigest(tx), fee: Number(fee), sponsor_key: credentialKeys(sponsorInfo).keys[0].verifyKey,
    height: scope.lastFinalizedBlockHeight.toString(),
  };
}

export async function verifyWallet(node, block, { buyer, message, signature }) {
  let account;
  try {
    account = AccountAddress.fromBase58(buyer);
  } catch {
    return false;
  }
  let info;
  try {
    info = await node.getAccountInfo(account, block);
  } catch (error) {
    if (error.code === 5 || error.code === 'NOT_FOUND') return false;
    throw error;
  }
  return Boolean(supportedAccount(buyer, info) && await verifyMessageSignature(message, signature, info));
}

export async function sign(terms) {
  const tx = unsignedTransfer(terms);
  if (!/^[a-f0-9]{64}$/i.test(terms.seed) || bodyDigest(tx) !== terms.body) {
    throw new Error('Signing configuration or transaction changed');
  }
  const sponsored = await Transaction.sponsor(tx, buildBasicAccountSigner(terms.seed));
  const accountInfo = {
    accountAddress: AccountAddress.fromBase58(terms.sponsor), accountThreshold: 1,
    accountCredentials: { 0: { value: { contents: { credentialPublicKeys: {
      threshold: 1, keys: { 0: { verifyKey: Buffer.from(terms.sponsor_key, 'hex') } },
    } } } } },
  };
  if (!await Transaction.verifySignature(sponsored, sponsored.signatures.sponsor, accountInfo)) {
    throw new Error('Sponsor signature does not match the finalized sponsor key');
  }
  return JSON.parse(Transaction.toJSONString(sponsored));
}

async function blockAt(node, height) {
  const hashes = await node.getBlocksAtHeight(height);
  const infos = await Promise.all(hashes.map(hash => node.getBlockInfo(hash)));
  const finalized = infos.find(info => info.finalized);
  if (!finalized) throw new Error('Finalized block at height unavailable');
  return finalized.blockHash;
}

async function blockForNonce(node, scope, terms) {
  const buyer = AccountAddress.fromBase58(terms.buyer);
  const nonce = BigInt(terms.nonce);
  const latest = await node.getAccountInfo(buyer, scope.lastFinalizedBlock);
  if (latest.accountNonce.value <= nonce) return null;
  let low = BigInt(terms.height) + 1n;
  let high = scope.lastFinalizedBlockHeight;
  while (low < high) {
    const mid = (low + high) / 2n;
    const account = await node.getAccountInfo(buyer, await blockAt(node, mid));
    if (account.accountNonce.value > nonce) high = mid;
    else low = mid + 1n;
  }
  return blockAt(node, low);
}

async function recover(node, scope, terms) {
  const tx = unsignedTransfer(terms);
  if (bodyDigest(tx) !== terms.body) throw new Error('Stored transaction changed');
  // The wallet hash accelerates a valid lookup. Recovery also works after a lost wallet response.
  let block;
  if (terms.hint) {
    try {
      const candidate = await node.getBlockItemStatus(TransactionHash.fromHexString(terms.hint));
      const summary = candidate?.outcome?.summary;
      if (candidate?.status === 'finalized' && summary?.sender?.toString() === terms.buyer &&
          summary?.sponsor?.sponsor?.toString() === terms.sponsor) block = candidate.outcome.blockHash;
    } catch (error) {
      if (error.code !== 5 && error.code !== 'NOT_FOUND') throw error;
    }
  }
  if (block) {
    const receipt = await readTransfer(node, block, tx, terms.hint);
    if (receipt) return receipt;
  }
  block = await blockForNonce(node, scope, terms);
  const receipt = block ? await readTransfer(node, block, tx) : null;
  if (receipt) return receipt;
  const final = await node.getBlockInfo(scope.lastFinalizedBlock);
  return final.blockSlotTime.getTime() > terms.expiry * 1000 ? { expired: true } : null;
}

async function readTransfer(node, block, tx, hint) {
  // The pinned RPC wrapper exposes its generated Queries client for raw block items.
  const entries = node.client.getBlockItems(BlockHash.toBlockHashInput(block)).responses;
  for await (const item of entries) {
    if (!item.hash || !matchesBody(item, tx)) continue;
    const hash = hex(item.hash.value);
    if (hint && hash !== hint) continue;
    const status = await node.getBlockItemStatus(TransactionHash.fromHexString(hash));
    const summary = status?.outcome?.summary;
    if (status?.status !== 'finalized' ||
        BlockHash.toHexString(status.outcome.blockHash) !== BlockHash.toHexString(block)) {
      throw new Error('Finalized block item status unavailable');
    }
    if (summary?.transactionType !== 'transfer' || !summary.transfer || !summary.sponsor) return null;
    return {
      tx_hash: hash, finalized_block: BlockHash.toHexString(block), outcome: 'success',
      payer: summary.sender.toString(), recipient: summary.transfer.to.toString(),
      amount_microccd: Number(feeUnits(summary.transfer.amount)),
      sponsor: summary.sponsor.sponsor.toString(), fee_microccd: Number(feeUnits(summary.sponsor.cost)),
    };
  }
  return null;
}

async function main() {
  const { action, ...terms } = JSON.parse(readFileSync(0, 'utf8'));
  if (action === 'sign') return sign(terms);
  const node = new ConcordiumGRPCNodeClient(
    'grpc.testnet.concordium.com', 20000, credentials.createSsl(), { timeout: 3500 },
  );
  const scope = await node.getConsensusStatus();
  if (BlockHash.toHexString(scope.genesisBlock) !== GENESIS) throw new Error('Expected Concordium Testnet');
  if (action === 'verify_wallet') return verifyWallet(node, scope.lastFinalizedBlock, terms);
  if (action === 'estimate') return estimate(node, scope, terms);
  if (action === 'recover') return recover(node, scope, terms);
  throw new Error('Unexpected checkout action');
}

if (process.argv[1]?.endsWith('judge-checkout.mjs')) {
  try {
    const result = await main();
    process.stdout.write(JSON.stringify(result) + '\n', () => process.exit(0));
  } catch {
    console.error('Concordium checkout operation unavailable.');
    process.exit(1);
  }
}
