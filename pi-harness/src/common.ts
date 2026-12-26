import { createHash } from 'node:crypto';

export type Data = Record<string, unknown>;
export function object(value: unknown): Data {
  return value && typeof value === 'object' && !Array.isArray(value) ? (value as Data) : {};
}
export function canonical(data: unknown): string {
  return JSON.stringify(data, (_, value) =>
    value && typeof value === 'object' && !Array.isArray(value)
      ? Object.fromEntries(
          Object.keys(value)
            .sort()
            .map((key) => [key, value[key]]),
        )
      : value,
  );
}
export const sha256 = (value: string | Buffer) => createHash('sha256').update(value).digest('hex');
export const actionKey = (step: string, callId: string) => 'loop-' + sha256(canonical([step, callId]));

export class Failure extends Error {
  constructor(
    readonly code: string,
    readonly status = 422,
  ) {
    super(code);
  }
}
export function safeCode(error: unknown) {
  return error instanceof Failure ? error.code : 'HARNESS_ERROR';
}
export function identifier(value: unknown): string {
  if (typeof value !== 'string' || !/^[A-Za-z0-9_-]{1,128}$/.test(value)) throw new Failure('INVALID_ID');
  return value;
}
export function feedback(details: unknown, isError = false) {
  return { content: [{ type: 'text' as const, text: JSON.stringify(details) }], details, isError };
}
