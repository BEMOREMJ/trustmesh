import { copyFileSync, mkdirSync } from 'node:fs';

const root = new URL('../../', import.meta.url);
const assets = new URL('trustmesh/console_web/assets/', root);
const output = new URL('.netlify-dist/', root);
const sdk = new URL('./node_modules/@concordium/web-sdk/lib/min/', import.meta.url);

mkdirSync(new URL('assets/', output), { recursive: true });
copyFileSync(new URL('trustmesh/console_web/judge.html', root), new URL('index.html', output));
for (const name of ['workspace.css', 'storefront.css', 'judge.js']) {
  copyFileSync(new URL(name, assets), new URL('assets/' + name, output));
}
for (const name of ['concordium.web.min.js', 'concordium.web.min.js.LICENSE.txt']) {
  copyFileSync(new URL(name, sdk), new URL('assets/' + name, output));
}
