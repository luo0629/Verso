import { createHmac, timingSafeEqual } from 'node:crypto';
import { sha256 } from '../common.js';

export function signHeaders(
  secret: string,
  scope: string,
  method: string,
  path: string,
  body: string | Buffer = '',
  timestamp = Math.floor(Date.now() / 1000),
  leaseId?: string,
) {
  if (!secret || !scope || /[\r\n]/.test(scope)) throw new Error('INVALID_AUTH_CONFIG');
  const signature = createHmac('sha256', secret)
    .update(
      [timestamp, method.toUpperCase(), path, scope, ...(leaseId ? [leaseId] : []), sha256(body)].join(
        '\n',
      ),
    )
    .digest('hex');
  return {
    'X-Verso-Timestamp': String(timestamp),
    'X-Verso-Run-Scope': scope,
    'X-Verso-Signature': signature,
    ...(leaseId ? { 'X-Verso-Lease': leaseId } : {}),
  };
}

export function verifySignature(
  secret: string,
  headers: Headers,
  method: string,
  path: string,
  body: string | Buffer = '',
  windowSeconds = 300,
): boolean {
  const time = headers.get('x-verso-timestamp') ?? '';
  const scope = headers.get('x-verso-run-scope');
  const signature = headers.get('x-verso-signature') ?? '';
  if (
    !secret ||
    !scope ||
    !/^\d{10}$/.test(time) ||
    !/^[0-9a-f]{64}$/.test(signature) ||
    Math.abs(Math.floor(Date.now() / 1000) - Number(time)) > windowSeconds
  )
    return false;
  const expected = signHeaders(
    secret,
    scope,
    method,
    path,
    body,
    Number(time),
    headers.get('x-verso-lease') ?? undefined,
  );
  return timingSafeEqual(Buffer.from(signature, 'hex'), Buffer.from(expected['X-Verso-Signature'], 'hex'));
}
