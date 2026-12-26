import { BlockList, isIP } from 'node:net';
import { domainToASCII } from 'node:url';
import { ProxyAgent, Agent, type Dispatcher } from 'undici';
import { Failure } from '../common.js';

function subnets(...entries: string[]) {
  const list = new BlockList();
  for (const item of entries) {
    const [ip, bits] = item.split('/');
    list.addSubnet(ip, Number(bits), ip.includes(':') ? 'ipv6' : 'ipv4');
  }
  return list;
}
const publicV6 = subnets('2000::/3');
const v6Exceptions = subnets(
  '2001:1::1/128',
  '2001:1::2/128',
  '2001:3::/32',
  '2001:4:112::/48',
  '2001:20::/28',
  '2001:30::/28',
);
const denied = subnets('0.0.0.0/32', '169.254.169.254/32', '224.0.0.0/4', '::/128', 'ff00::/8');
const restricted = subnets(
  '0.0.0.0/8',
  '10.0.0.0/8',
  '127.0.0.0/8',
  '169.254.0.0/16',
  '172.16.0.0/12',
  '192.0.0.0/24',
  '192.0.2.0/24',
  '192.168.0.0/16',
  '198.18.0.0/15',
  '198.51.100.0/24',
  '203.0.113.0/24',
  '240.0.0.0/4',
  '2001::/23',
  '2001:db8::/32',
  '2002::/16',
  '3fff::/20',
);
const metadata = new Set(['metadata.google.internal', 'metadata.goog', 'metadata.azure.internal']);
const invalid = (): never => {
  throw new Failure('INVALID_SERVICE_URL');
};

export function validateEndpoint(url: string, { allowPrivate = false } = {}): string {
  // WHATWG URL normalizes short, octal and Unicode IPv4 before exposing hostname.
  // Classify the original authority first, including empty credentials and IPV6 suffixes.
  if (typeof url !== 'string' || /[\x00-\x20\x7f\\?#]/.test(url)) return invalid();
  const match = /^(https?):\/\/(\[[^\]]+\]|[^/:@\[\]%]+)(?::(\d+))?(\/.*)?$/is.exec(url);
  if (!match) return invalid();
  const [, scheme, raw, port, path = ''] = match;
  if (port && (+port < 1 || +port > 65535)) return invalid();
  const ipv6 = raw.startsWith('[');
  const ip = ipv6 ? raw.slice(1, -1) : raw;
  let host: string;
  if (isIP(ip) && !ip.includes('%')) {
    if (ipv6 !== (isIP(ip) === 6)) return invalid();
    const family = ipv6 ? 'ipv6' : 'ipv4';
    if (denied.check(ip, family)) return invalid();
    host = new URL('http://' + raw).hostname;
    if (
      !allowPrivate &&
      ((ipv6 && !publicV6.check(ip, 'ipv6')) ||
        (restricted.check(ip, family) &&
          !(ipv6 ? v6Exceptions.check(ip, 'ipv6') : ['192.0.0.9', '192.0.0.10'].includes(ip))))
    )
      return invalid();
  } else {
    if (ipv6) return invalid();
    host = domainToASCII(raw.replace(/\.+$/, '')).toLowerCase();
    if (
      isIP(host) ||
      host.length > 253 ||
      metadata.has(host) ||
      /\.(test|invalid)$/.test(host) ||
      !host.split('.').every((label) => /^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$/.test(label))
    )
      return invalid();
    if (
      !allowPrivate &&
      (!host.includes('.') ||
        host === 'localhost.localdomain' ||
        /\.(localhost|local|internal|home\.arpa)$/.test(host))
    )
      return invalid();
  }
  const protocol = scheme.toLowerCase();
  const suffix = port && +port !== (protocol === 'https' ? 443 : 80) ? ':' + Number(port) : '';
  return protocol + '://' + host + suffix + path.replace(/\/+$/, '');
}

export function proxyFor(url: URL, env = process.env): string | undefined {
  const get = (key: string) => env[key.toLowerCase()] ?? env[key];
  const host = url.hostname.replace(/^\[|\]$/g, '');
  if (
    get('NO_PROXY')
      ?.toLowerCase()
      .split(/[,\s]+/)
      .some((entry) => {
        const name = entry.replace(/^\*?\./, '');
        return (
          name &&
          (name === '*' ||
            [url.host, host, url.hostname].some(
              (candidate) => candidate === name || candidate.endsWith('.' + name),
            ))
        );
      })
  )
    return;
  const proxy = get(url.protocol === 'https:' ? 'HTTPS_PROXY' : 'HTTP_PROXY') || get('ALL_PROXY');
  return proxy ? (proxy.includes('://') ? proxy : 'http://' + proxy) : undefined;
}
const pool = new Map<string, Dispatcher>();
function dispatcher(proxy = '') {
  let agent = pool.get(proxy);
  if (!agent) {
    try {
      agent = proxy
        ? new ProxyAgent({ uri: proxy.replace(/^socks5h:/i, 'socks5:'), proxyTunnel: false })
        : new Agent();
    } catch {
      throw new Failure('INVALID_PROXY');
    }
    pool.set(proxy, agent);
  }
  return agent;
}
export async function closeTransports() {
  const pending = Array.from(pool.values(), (d) => d.close());
  pool.clear();
  await Promise.all(pending);
}
export function createSafeFetch(opts: {
  allowPrivate: boolean;
  timeoutMs?: number;
  origin?: string;
  streamQuery?: '?alt=sse' | '?beta=true';
}): typeof fetch {
  return async (input, init) => {
    const raw = input instanceof Request ? input.url : String(input);
    const base =
      opts.streamQuery && raw.endsWith(opts.streamQuery) ? raw.slice(0, -opts.streamQuery.length) : raw;
    validateEndpoint(base, opts);
    const target = new URL(raw);
    if (opts.origin && target.origin !== opts.origin) return invalid();
    const signal = init?.signal ?? (input instanceof Request ? input.signal : undefined);
    const timeout = AbortSignal.timeout(opts.timeoutMs ?? 120000);
    const options = {
      ...init,
      redirect: 'error' as const,
      dispatcher: dispatcher(proxyFor(target)),
      signal: signal ? AbortSignal.any([signal, timeout]) : timeout,
    };
    const response = await fetch(input, options);
    if (response.status >= 300 && response.status < 400) {
      await response.body?.cancel();
      throw new Failure('SERVICE_REDIRECT_BLOCKED', 502);
    }
    if (!response.body) return response;
    const limit = 1048576;
    if (Number(response.headers.get('content-length')) > limit) {
      await response.body.cancel();
      throw new Failure('RESPONSE_LIMIT');
    }
    let size = 0;
    const body = response.body.pipeThrough(
      new TransformStream<Uint8Array, Uint8Array>({
        transform(chunk, controller) {
          if ((size += chunk.byteLength) > limit) throw new Failure('RESPONSE_LIMIT');
          controller.enqueue(chunk);
        },
      }),
    );
    return new Response(body, { status: response.status, headers: response.headers });
  };
}
