import { Failure, identifier, type Data } from '../common.js';
import { signHeaders } from '../server/auth.js';
import type { Connection } from '../providers/model-resolver.js';
import type { AssistantMessage } from '@earendil-works/pi-ai';

export type Admission = {replayedCorrection:Data} | { replayedMessage: AssistantMessage } | { callId: string; connection: Connection };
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
    if (
      url.origin !== new URL(this.apiUrl).origin ||
      !(url.pathname === '/internal/mcp' || url.pathname.startsWith('/internal/harness/'))
    )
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
    return fetch(req, {
      redirect: 'error',
      signal: AbortSignal.any([req.signal, AbortSignal.timeout(30000)]),
    });
  };

  private async request<T>(path: string, data?: Data, method = 'POST'): Promise<T> {
    const res = await this.signedFetch(this.apiUrl + '/internal/harness/' + path, {
      method,
      headers: { 'Content-Type': 'application/json' },
      body: data ? JSON.stringify({ ...data, loopId: this.loopId, leaseId: this.leaseId }) : undefined,
    });
    if (!res.ok && !(path.endsWith('/submit') && res.status === 422)) {
      const detail=await res.json().catch(()=>null) as {error?:{code?:string}}|null;
      const code=detail?.error?.code;
      throw new Failure(code && /^[A-Z_]{2,64}$/.test(code)?code:'CONTROL_REJECTED',res.status);
    }
    const body = await res.text();
    return body ? JSON.parse(body) : ({} as T);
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
    return this.request<{ accepted: boolean; recoverable?: boolean; code?: string; feedback?: Data; errors?: unknown; result?: unknown }>(
      this.path('submit'),
      data,
    );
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
