import {
  AccountAddress, BlockHash, CcdAmount, TransactionExpiry, convertEnergyToMicroCcd,
} from '@concordium/web-sdk';
import { ConcordiumGRPCNodeClient, credentials } from '@concordium/web-sdk/nodejs';
import { Transaction } from '@concordium/web-sdk/transactions';
import { CONCORDIUM_TESTNET_CAIP2 as network } from '@x402/concordium';

const recipient = '3J3EkuncTnNJeFZzcyCvuPZhS2QH1dCvDpA3b3P5Su381Eay9Y';
const genesis = '4221332d34e1694168c2a0c0b3fd0f273809612cb13d000d5c2e00e85f50f796';
const amountMicroCCD = 100_000n;
const [buyer, sponsor, maxFee] = process.argv.slice(2);

if (![4, 5].includes(process.argv.length) || new Set([buyer, sponsor, recipient]).size !== 3
    || (maxFee !== undefined && !/^[1-9][0-9]*$/.test(maxFee))) {
  console.error('Usage: node preflight.mjs BUYER_PUBLIC_ADDRESS SPONSOR_PUBLIC_ADDRESS [MAX_FEE_MICROCCD]');
  process.exit(1);
}

try {
  const addresses = { buyer, sponsor, recipient };
  const parsed = Object.fromEntries(Object.entries(addresses).map(
    ([role, address]) => [role, AccountAddress.fromBase58(address)],
  ));
  const node = new ConcordiumGRPCNodeClient(
    'grpc.testnet.concordium.com', 20000, credentials.createSsl(), { timeout: 8_000 },
  );
  const consensus = await node.getConsensusStatus();
  if (BlockHash.toHexString(consensus.genesisBlock) !== genesis) throw new Error('Unexpected Testnet genesis');
  const block = consensus.lastFinalizedBlock;
  const [params, ...infos] = await Promise.all([
    node.getBlockChainParameters(block),
    ...Object.entries(parsed).map(async ([role, address]) => [role, await node.getAccountInfo(address, block)]),
  ]);
  const accounts = Object.fromEntries(infos);
  for (const [role, account] of infos) {
    if (account.accountAddress.toString() !== addresses[role]) throw new Error('Use canonical address for ' + role);
    if (role === 'recipient') continue;
    const keys = account.accountCredentials[0]?.value?.contents?.credentialPublicKeys;
    if (account.accountThreshold !== 1 || keys?.threshold !== 1 || !keys.keys[0]) {
      throw new Error('Expected the single-signature wallet shape for ' + role);
    }
  }
  // Match the pinned Exact client's native transaction builder and default signature counts.
  const transaction = Transaction.transfer({
    toAddress: parsed.recipient, amount: CcdAmount.fromMicroCcd(amountMicroCCD),
  }).addMetadata({
    sender: parsed.buyer,
    nonce: accounts.buyer.accountNonce,
    expiry: TransactionExpiry.fromEpochSeconds(Math.floor(Date.now() / 1_000) + 55),
  }).addSponsor(parsed.sponsor).build();
  const energy = Transaction.getEnergyCost(transaction);
  const fee = CcdAmount.toMicroCcd(convertEnergyToMicroCcd(energy, params));
  const available = Object.fromEntries(infos.map(
    ([role, account]) => [role, CcdAmount.toMicroCcd(account.accountAvailableBalance).toString()],
  ));
  const balancesCoverEstimate = BigInt(available.buyer) >= amountMicroCCD && BigInt(available.sponsor) >= fee;
  const underFeeLimit = maxFee === undefined ? undefined : BigInt(fee) <= BigInt(maxFee);
  console.log(JSON.stringify({
    network, finalizedBlock: BlockHash.toHexString(block), asset: 'CCD', ...addresses,
    amountMicroCCD: amountMicroCCD.toString(), availableMicroCCD: available,
    energy: energy.value.toString(), estimatedSponsorFeeMicroCCD: fee.toString(), balancesCoverEstimate, maxFeeMicroCCD: maxFee, underFeeLimit,
  }, null, 2));
  if (!balancesCoverEstimate || underFeeLimit === false) process.exitCode = 1;
} catch (error) {
  console.error('Read-only preflight failed: ' + (error instanceof Error ? error.message : 'unknown error'));
  // gRPC DEADLINE_EXCEEDED and UNAVAILABLE are retryable for these reads.
  process.exitCode = [4, 14].includes(error?.code) ? 75 : 1;
}
