import { BlockHash, CcdAmount, TransactionHash } from '@concordium/web-sdk';
import { ConcordiumGRPCNodeClient, credentials } from '@concordium/web-sdk/nodejs';
import { CONCORDIUM_TESTNET_CAIP2 as network } from '@x402/concordium';

const genesis = '4221332d34e1694168c2a0c0b3fd0f273809612cb13d000d5c2e00e85f50f796';
const [txHash] = process.argv.slice(2);
const checkNetwork = txHash === '--check-network';

try {
  if (process.argv.length !== 3 || (!checkNetwork && !/^[a-f0-9]{64}$/.test(txHash))) {
    throw new Error('Expected a transaction hash or --check-network');
  }
  const node = new ConcordiumGRPCNodeClient(
    'grpc.testnet.concordium.com', 20000, credentials.createSsl(), { timeout: 6_000 },
  );
  const consensus = await node.getConsensusStatus();
  if (BlockHash.toHexString(consensus.genesisBlock) !== genesis) throw new Error('Unexpected Testnet genesis');
  if (checkNetwork) {
    const proof = { network, finalized_block: BlockHash.toHexString(consensus.lastFinalizedBlock) };
    await new Promise(resolve => process.stdout.write(JSON.stringify(proof) + '\n', resolve));
    process.exit(0);
  }
  let result;
  try {
    result = await node.getBlockItemStatus(TransactionHash.fromHexString(txHash));
  } catch (error) {
    if (error.code !== 5 && error.code !== 'NOT_FOUND') throw error;
  }

  const summary = result?.outcome?.summary;
  if (result?.status !== 'finalized' || summary?.transactionType !== 'transfer'
      || !summary.transfer || !summary.sponsor) {
    process.stdout.write('null\n', () => process.exit(0));
  } else {
    const evidence = {
      network, tx_hash: txHash, finalized_block: BlockHash.toHexString(result.outcome.blockHash),
      outcome: 'success', payer: summary.sender.toString(), recipient: summary.transfer.to.toString(),
      asset: 'CCD', amount_microccd: CcdAmount.toMicroCcd(summary.transfer.amount).toString(),
      sponsor: summary.sponsor.sponsor.toString(),
      fee_microccd: CcdAmount.toMicroCcd(summary.sponsor.cost).toString(),
    };
    process.stdout.write(JSON.stringify(evidence) + '\n', () => process.exit(0));
  }
} catch {
  console.error('Finalized Testnet transaction query failed.');
  process.exit(1);
}
