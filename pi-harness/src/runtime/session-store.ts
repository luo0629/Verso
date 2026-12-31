import { Failure, identifier, type Data } from '../common.js';
import { assertCatalog, assertResult, type Invocation } from '../tools/domain.js';
import { signHeaders } from '../server/auth.js';
import type { Connection } from '../providers/model-resolver.js';
import type { AssistantMessage } from '@earendil-works/pi-ai';

export type Admission =
  | { replayedCorrection: Data }
  | { replayedMessage: AssistantMessage }
  | { callId: string; connection: Connection };
export interface Gateway {
  admitModelCall(data: Data): Promise<Admission>;
  settleModelCall(data: Data): Promise<void>;
}
export class SessionStore implements Gateway {
  constructor(
    readonly apiUrl: string,
    private secret: string,
    readonly scope: string,
    readonly loopId: string,
    private leaseId?: string,
  ) {
    identifier(loopId);
  }

  signedFetch: typeof fetch = async (input, init) => {
    const req = new Request(input, init);
    const url = new URL(req.url);
    if (url.origin !== new URL(this.apiUrl).origin || !url.pathname.startsWith('/internal/harness/'))
      throw new Failure('INVALID_CONTROL_TARGET');
    const body = Buffer.from(await req.clone().arrayBuffer());
    const signed = signHeaders(
      this.secret,
      this.scope,
      req.method,
      url.pathname + url.search,
      body,
      undefined,
      this.leaseId,
    );
    for (const [key, value] of Object.entries(signed)) req.headers.set(key, value);
    return fetch(req, { redirect: 'error' });
  };

  private async request<T>(
    path: string,
    data?: Data,
    method = 'POST',
    signal?: AbortSignal,
    timeoutMs = 30000,
  ): Promise<T> {
    const invoke = path.endsWith('/invoke-tool');
    const catalog = path.endsWith('/tool-catalog');
    const timeout = AbortSignal.timeout(timeoutMs);
    const combined = signal ? AbortSignal.any([signal, timeout]) : timeout;
    if (signal?.aborted)
      throw signal.reason instanceof Failure ? signal.reason : new Failure('CANCELLED');
    try {
      const res = await this.signedFetch(this.apiUrl + '/internal/harness/' + path, {
        method,
        signal: combined,
        headers: { 'Content-Type': 'application/json' },
        body: data ? JSON.stringify({ ...data, loopId: this.loopId, leaseId: this.leaseId }) : undefined,
      });
      if (!res.ok && !(path.endsWith('/submit') && res.status === 422)) {
        if ((invoke || catalog) && ![401, 403, 409, 422].includes(res.status))
          throw new Failure(invoke ? 'TOOL_OUTCOME_UNKNOWN' : 'CONTROL_UNAVAILABLE', 502);
        const detail = (await res.json().catch(() => null)) as { error?: { code?: string } } | null;
        const code = detail?.error?.code;
        throw new Failure(
          typeof code === 'string' && /^[A-Z][A-Z0-9_]{1,63}$/.test(code) ? code : 'CONTROL_REJECTED',
          res.status,
        );
      }
      if (
        (invoke || catalog) &&
        (res.status !== 200 ||
          res.headers.get('content-type')?.split(';')[0].trim().toLowerCase() !== 'application/json')
      )
        throw new Failure(invoke ? 'TOOL_OUTCOME_UNKNOWN' : 'INVALID_TOOL_CATALOG', 502);
      const body = new TextDecoder('utf-8', { fatal: true }).decode(await res.arrayBuffer());
      combined.throwIfAborted();
      try {
        return body ? JSON.parse(body) : ({} as T);
      } catch {
        throw new Failure(
          invoke ? 'TOOL_OUTCOME_UNKNOWN' : catalog ? 'INVALID_TOOL_CATALOG' : 'CONTROL_UNAVAILABLE',
          502,
        );
      }
    } catch (error) {
      if (combined.reason instanceof Failure) throw combined.reason;
      if (error instanceof Failure) throw error;
      throw new Failure(invoke ? 'TOOL_OUTCOME_UNKNOWN' : 'CONTROL_UNAVAILABLE', 502);
    }
  }

  async toolCatalog(signal: AbortSignal) {
    const value = await this.request<unknown>(this.path('tool-catalog'), {}, 'POST', signal, 10000);
    assertCatalog(value);
    return value;
  }

  async invokeTool(payload: Invocation, signal: AbortSignal) {
    const value = await this.request<unknown>(this.path('invoke-tool'), { ...payload }, 'POST', signal);
    assertResult(value);
    return value;
  }

  private path(action: string) {
    return 'loops/' + this.loopId + '/' + action;
  }
  async claim(data: Data) {
    const claim = await this.request<{ leaseId: string; leaseSeconds: number }>(this.path('claim'), data);
    if (!claim.leaseId || !Number.isFinite(claim.leaseSeconds) || !(claim.leaseSeconds > 0))
      throw new Failure('LEASE_DENIED', 409);
    this.leaseId = claim.leaseId;
    return claim;
  }
  heartbeat() {
    return this.request<{ valid: boolean }>(this.path('heartbeat'), {});
  }
  saveState(state: Data) {
    return this.request<void>(this.path('state'), { state }, 'PUT');
  }
  loadState<T>() {
    return this.request<{ state?: T; actions?: Data[] }>(this.path('state'), undefined, 'GET');
  }
  admitModelCall(data: Data) {
    return this.request<Admission>('gateway/admit', data);
  }
  settleModelCall(data: Data) {
    return this.request<void>('gateway/settle', data);
  }
  recordToolAction(data: Data) {
    return this.request<void>(this.path('actions'), data);
  }
  recordQuestion(data: Data) {
    return this.request<Data>(this.path('questions'), data);
  }
  submitDelivery(data: Data) {
    return this.request<{
      accepted: boolean;
      recoverable?: boolean;
      code?: string;
      feedback?: Data;
      errors?: unknown;
      result?: unknown;
    }>(this.path('submit'), data);
  }
  finishLoop(data: Data) {
    return this.request<void>(this.path('finish'), data);
  }
  delegate<T>(data: Data) {
    return this.request<T>(this.path('delegate'), data);
  }
  verifyRun(data: Data) {
    return this.request<{ allowed: boolean }>('auth/verify-run', data);
  }
}
