import { createRequire } from 'node:module';
import { pathToFileURL } from 'node:url';

// Render installs the checkout lockfile under payment/. Older local proofs may
// use the standalone contracts/ installation.
const resolver = createRequire(new URL('./payment/package.json', import.meta.url));
const { BlockHash, ContractAddress, Parameter, ReceiveName, ReturnValue } =
    await import(pathToFileURL(resolver.resolve('@concordium/web-sdk')).href);
const { ConcordiumGRPCNodeClient, credentials } =
    await import(pathToFileURL(resolver.resolve('@concordium/web-sdk/nodejs')).href);

const [token, endpoint = 'grpc.testnet.concordium.com:20000'] = process.argv.slice(2);
const node = new URL(`https://${endpoint}`);
if (!node.port || node.username || node.password || node.pathname !== '/' || node.search || node.hash) {
    throw new Error('Expected a Concordium node host and port');
}

const client = new ConcordiumGRPCNodeClient(
    node.hostname, Number(node.port), credentials.createSsl(), { timeout: 4000 },
);
try {
    const consensus = await client.getConsensusStatus();
    const genesis = BlockHash.toHexString(consensus.genesisBlock);
    if (genesis !== '4221332d34e1694168c2a0c0b3fd0f273809612cb13d000d5c2e00e85f50f796') {
        throw new Error('Unexpected Testnet genesis');
    }
    const finalizedBlock = consensus.lastFinalizedBlock;
    const contract = ContractAddress.create(12802n, 0n);
    const proof = { genesis, finalized_block: BlockHash.toHexString(finalizedBlock) };
    if (token === 'probe') {
        await client.getInstanceInfo(contract, finalizedBlock);
    } else {
        const parameter = Buffer.alloc(9);
        parameter[0] = 8;
        parameter.writeBigUInt64LE(BigInt(token), 1);
        const result = await client.invokeContract({
            contract,
            method: ReceiveName.fromString('CIS-8004.agentOf'),
            parameter: Parameter.fromHexString(parameter.toString('hex')),
        }, finalizedBlock);
        if (result?.tag !== 'success' || !result.returnValue) {
            throw new Error('The finalized Registry query failed');
        }
        proof.agent_view_hex = ReturnValue.toHexString(result.returnValue);
    }
    process.stdout.write(`${JSON.stringify(proof)}\n`, () => process.exit(0));
} catch (error) {
    console.error(error instanceof Error ? error.message : 'Registry query failed');
    const temporary = ['UNAVAILABLE', 'DEADLINE_EXCEEDED', 14, 4].includes(error?.code);
    process.exit(temporary ? 75 : 1);
}
