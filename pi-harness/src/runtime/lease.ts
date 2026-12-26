import { Failure } from '../common.js';

export function startLease(
  seconds: number,
  heartbeat: () => Promise<{ valid: boolean }>,
  controller: AbortController,
) {
  const ttl = seconds * 1000;
  let deadline = performance.now() + ttl;
  let closed = false,
    pending = false;
  function lose() {
    if (!closed) controller.abort(new Failure('LEASE_LOST', 409));
  }
  function active() {
    if (performance.now() >= deadline) lose();
    return !closed && !controller.signal.aborted;
  }
  const timer = setInterval(async () => {
    if (!active() || pending) return;
    pending = true;
    const start = performance.now();
    try {
      if ((await heartbeat()).valid !== true || !active()) lose();
      else deadline = start + ttl;
    } catch {
      lose();
    } finally {
      pending = false;
    }
  }, ttl / 3);
  timer.unref();
  return {
    active,
    close() {
      closed = true;
      clearInterval(timer);
    },
  };
}
