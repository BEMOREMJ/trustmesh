import { once } from 'node:events';
import express from 'express';
import { CONCORDIUM_TESTNET_CAIP2 as network } from '@x402/concordium';
import { ExactConcordiumScheme as FacilitatorScheme } from '@x402/concordium/exact/facilitator';
import { ExactConcordiumScheme as ServerScheme } from '@x402/concordium/exact/server';
import { x402Facilitator } from '@x402/core/facilitator';
import { decodePaymentRequiredHeader } from '@x402/core/http';
import { HTTPFacilitatorClient } from '@x402/core/server';
import { paymentMiddleware, x402ResourceServer } from '@x402/express';

const payTo = '3J3EkuncTnNJeFZzcyCvuPZhS2QH1dCvDpA3b3P5Su381Eay9Y';
const sponsor = '3oPfuWN3BfDHa2GFstC9SkrSFkTWFKdrg2c9cLdpGjphewLJeL'; // Public fixture only.
const path = '/v1/purchases/1a3b9702-54a7-4ec0-b30b-52400d48921a/report';
const servers = [];

async function listen(app) {
  const server = app.listen(0, '127.0.0.1');
  servers.push(server);
  await once(server, 'listening');
  return 'http://127.0.0.1:' + server.address().port;
}

try {
  const facilitator = new x402Facilitator().register(network, new FacilitatorScheme({
    signer: { getAddress: () => sponsor, getNetwork: () => network },
  }));
  const support = express();
  support.get('/supported', (_request, response) => response.json(facilitator.getSupported()));
  const client = new HTTPFacilitatorClient({ url: await listen(support) });
  const { kinds } = await client.getSupported();
  if (!kinds.some(kind => kind.x402Version === 2 && kind.scheme === 'exact'
      && kind.network === network && kind.extra?.feePayer === sponsor)) {
    throw new Error('Facilitator did not advertise the expected Testnet Exact scheme');
  }

  const app = express();
  const server = new x402ResourceServer(client).register(network, new ServerScheme());
  let deliveries = 0;
  app.use(paymentMiddleware({ ['GET ' + path]: {
    accepts: [{ scheme: 'exact', network, payTo, maxTimeoutSeconds: 60,
      price: { amount: '100000', asset: 'CCD' }, extra: { paymentFlow: 'upfront' } }],
    description: 'Synthetic Westlands cafe report',
    mimeType: 'application/json',
  } }, server));
  app.get(path, (_request, response) => {
    deliveries++;
    response.json({ report: 'Westlands demo fixture' });
  });

  const resource = (await listen(app)) + path;
  for (let index = 0; index < 2; index++) {
    const response = await fetch(resource, { signal: AbortSignal.timeout(10_000), redirect: 'error' });
    if (response.status !== 402 || (await response.text()).includes('Westlands demo fixture')) {
      throw new Error('Expected an unpaid gate without report delivery');
    }
    const challenge = decodePaymentRequiredHeader(response.headers.get('payment-required'));
    const [offer] = challenge.accepts;
    if (challenge.x402Version !== 2 || challenge.resource?.url !== resource || challenge.accepts.length !== 1
        || offer.scheme !== 'exact' || offer.network !== network || offer.payTo !== payTo
        || offer.asset !== 'CCD' || offer.amount !== '100000' || offer.maxTimeoutSeconds !== 60
        || offer.extra?.feePayer !== sponsor || offer.extra?.paymentFlow !== 'upfront') {
      throw new Error('Unexpected x402 challenge terms');
    }
    console.log(JSON.stringify({ status: response.status, challenge }));
  }
  if (deliveries !== 0) throw new Error('The unpaid route reached the delivery handler');
  console.log(JSON.stringify({ deliveries, transport: 'loopback', funded: false }));
} finally {
  for (const server of servers) {
    server.close();
    server.closeAllConnections();
  }
}
