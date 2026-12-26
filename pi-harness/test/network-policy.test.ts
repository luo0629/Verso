import { afterEach, expect, test, vi } from 'vitest';
import { gzipSync } from 'node:zlib';
import {
  createSafeFetch,
  validateEndpoint,
  proxyFor,
  closeTransports,
} from '../src/providers/network-policy.js';
import { mock } from './loopback.js';

afterEach(async () => {
  vi.unstubAllEnvs();
  await closeTransports();
});
test.each([
  'ftp://api.example/v1',
  'https:///missing',
  'https://',
  'http://169.254.169.254/latest/meta-data',
  'http://[::ffff:169.254.169.254]/',
  'http://0.0.0.0',
  'http://[::]',
  'http://224.0.0.1',
  'http://[ff02::1]',
  'https://metadata.google.internal/v1',
  'https://metadata.goog',
  'https://metadata.azure.internal',
  'https://METADATA.GOOGLE.INTERNAL./v1',
  'https://user:secret@api.example',
  'https://user@api.example',
  'https://api.example?token=secret',
  'https://api.example#fragment',
  'https://api.example?',
  'https://api.example#',
  'https://api.example\\@other.example',
  'https://api.example/\npath',
  ' https://api.example',
  'https://api.example/secret',
  'https://2130706433',
  'https://0177.0.0.1',
  'https://0x7f.1',
  'https://0x7f000001',
  'https://2130706433.',
  'https://２１３０７０６４３３',
  'https://１２７。０。０。１',
  'https://[v1.internal.example]',
  'https://-invalid.example',
  'https://api..example',
  'https://api_.example',
  'https://api.example:0',
  'https://api.example:65536',
  'https://api.example:bad',
  'https://[::1]extra',
  'https://host.test',
  'https://host.invalid',
  'https://aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa.example',
  'https://aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa.aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa.aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa.aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa',
  'https://@example.com',
  'http://127.1',
  'http://%31%32%37.0.0.1',
  'http://[::ffff:0.0.0.0]',
])('rejects %s', (url) => {
  for (const allowPrivate of [true, false])
    expect(() => validateEndpoint(url, { allowPrivate })).toThrow('INVALID_SERVICE_URL');
});
test.each([
  ['https://ANY-SUPPLIER.Example.:443/api/v1/', 'https://any-supplier.example/api/v1'],
  ['http://relay.example:80/v1/', 'http://relay.example/v1'],
  ['HTTPS://api.example:8443/v1/', 'https://api.example:8443/v1'],
  ['http://relay.example:3000/v1', 'http://relay.example:3000/v1'],
  ['https://8.8.8.8/v1', 'https://8.8.8.8/v1'],
  ['https://[2606:4700:4700:0:0:0:0:1111]/v1', 'https://[2606:4700:4700::1111]/v1'],
  ['https://bücher.example/v1', 'https://xn--bcher-kva.example/v1'],
  ['https://llm-api.reachany.cn/v1', 'https://llm-api.reachany.cn/v1'],
])('normalizes %s', (input, expected) => expect(validateEndpoint(input)).toBe(expected));
test.each([
  'http://127.0.0.1:11434/v1',
  'http://localhost:3000/v1',
  'http://192.168.1.10:8080/v1',
  'http://[::1]:8000/v1',
  'http://one-api:3000/v1',
  'http://localhost.localdomain/v1',
  'http://gateway.local/v1',
  'http://api.internal/v1',
  'http://router.home.arpa/v1',
  'http://relay.localhost/v1',
  'http://169.254.1.1/v1',
  'http://[fe80::1]/v1',
  'http://198.18.0.1/v1',
  'http://[2001:2::1]/v1',
  'http://[::ffff:8.8.8.8]/v1',
  'http://[2002:0808:0808::1]/v1',
  'http://[2001:0:4136:e378:8000:63bf:3fff:fdd2]/v1',
])('private opt-in %s', (url) => {
  expect(() => validateEndpoint(url)).toThrow();
  expect(validateEndpoint(url, { allowPrivate: true })).toBeTruthy();
});
test.each([
  ['HTTPS_PROXY', 'https://relay.example:8443/v1', 'http://proxy.example:8080', ''],
  ['HTTP_PROXY', 'http://relay.example:3000/v1', 'http://proxy.example:8080', ''],
  ['ALL_PROXY', 'https://relay.example/v1', 'socks5://proxy.example:1080', ''],
  ['ALL_PROXY', 'http://relay.example/v1', 'socks5h://proxy.example:1080', ''],
  ['https_proxy', 'https://relay.example/v1', 'https://proxy.example:8443', ''],
  ['HTTPS_PROXY', 'https://relay.example/v1', 'http://proxy.example:8080', 'relay.example'],
  ['HTTP_PROXY', 'http://relay.example:3000/v1', 'http://proxy.example:8080', 'relay.example:3000'],
  ['HTTPS_PROXY', 'https://relay.example/v1', 'http://proxy.example:8080', '*'],
  ['HTTP_PROXY', 'http://[::1]:3000/v1', 'http://proxy.example:8080', '::1'],
  ['HTTP_PROXY', 'http://[::1]:3000/v1', 'http://proxy.example:8080', '[::1]:3000'],
])('proxy selection %s %s', (key, url, proxy, no) => {
  expect(proxyFor(new URL(url), { [key]: proxy, NO_PROXY: no })).toBe(no ? undefined : proxy);
});
test('query grants apply only to the two provider protocol literals', async () => {
  const server = await mock((req, res) => {
    expect(req.url).toBe('/stream?alt=sse');
    res.end('ok');
  });
  vi.stubEnv('NO_PROXY', '*');
  try {
    const url = server.url + '/stream?alt=sse';
    const safe = createSafeFetch({ allowPrivate: true, streamQuery: '?alt=sse' });
    await expect(createSafeFetch({ allowPrivate: true })(url)).rejects.toThrow('INVALID_SERVICE_URL');
    expect(await (await safe(url)).text()).toBe('ok');
    await expect(safe(url + '&extra=1')).rejects.toThrow('INVALID_SERVICE_URL');
    await expect(safe(url + '?alt=sse')).rejects.toThrow('INVALID_SERVICE_URL');
  } finally {
    server.close();
  }
});
test('blocks private dispatch and redirects, including override', async () => {
  vi.stubEnv('NO_PROXY', '*');
  let hits = 0;
  const server = await mock((_, res) => {
    hits++;
    res.writeHead(307, { Location: '/secret' });
    res.end();
  });
  try {
    await expect(createSafeFetch({ allowPrivate: false })(server.url)).rejects.toThrow(
      'INVALID_SERVICE_URL',
    );
    await expect(
      createSafeFetch({ allowPrivate: true })(server.url, { redirect: 'follow' }),
    ).rejects.toThrow();
    expect(hits).toBe(1);
  } finally {
    server.close();
  }
});
test('routes absolute targets through a local proxy and decompresses once', async () => {
  const proxy = await mock((req, res) => {
    expect(req.url).toBe('http://relay.example/v1');
    expect(req.headers.host).toBe('relay.example');
    res.writeHead(200, { 'content-encoding': 'gzip' });
    res.end(gzipSync('ok'));
  });
  try {
    vi.stubEnv('NO_PROXY', '').stubEnv('HTTP_PROXY', proxy.url);
    const safe = createSafeFetch({ allowPrivate: false });
    for (let i = 0; i < 2; i++) expect(await (await safe('http://relay.example/v1')).text()).toBe('ok');
    vi.stubEnv('HTTP_PROXY', 'bad://private@proxy.example');
    await expect(safe('http://relay.example/v1')).rejects.toThrow('INVALID_PROXY');
  } finally {
    proxy.close();
  }
});
