import { randomUUID } from 'node:crypto';
import { Redis } from 'ioredis';
import type { Data } from '../common.js';

export type EventType =
  | 'agent.started'
  | 'agent.delegated'
  | 'agent.delta'
  | 'agent.tool.started'
  | 'agent.tool.finished'
  | 'agent.usage'
  | 'agent.steering'
  | 'agent.waiting_human'
  | 'agent.waiting_external'
  | 'agent.completed'
  | 'agent.stopped';
export type Emit = (type: EventType, data?: Data) => void;
export type RunEvent = { id: string; runId: string; type: EventType; data: Data; source: string };
type Listener = (event: RunEvent) => void;
const channel = 'verso:agent-events';

export class EventBroker {
  private readonly source = randomUUID();
  private listeners = new Map<string, Set<Listener>>();
  private publisher?: Redis;
  private subscriber?: Redis;
  private subscribed = false;
  constructor(url?: string) {
    if (!url) return;
    const pub = (this.publisher = new Redis(url, { enableOfflineQueue: false, maxRetriesPerRequest: 1 }));
    const sub = (this.subscriber = pub.duplicate());
    pub.on('error', () => {});
    sub.on('error', () => {});
    sub.on('close', () => {
      this.subscribed = false;
    });
    sub.on('ready', () => {
      void sub
        .subscribe(channel)
        .then(() => {
          this.subscribed = true;
        })
        .catch(() => {});
    });
    sub.on('message', (_, message) => {
      try {
        const event: RunEvent = JSON.parse(message);
        if (event.source !== this.source && /^agent\.[a-z.\_]+$/.test(event.type)) this.dispatch(event);
      } catch {
        /* Ignore malformed bus messages. */
      }
    });
  }
  get ready() {
    return !this.publisher || (this.publisher.status === 'ready' && this.subscribed);
  }
  subscribe(runId: string, fn: Listener) {
    const set = this.listeners.get(runId) ?? new Set<Listener>();
    this.listeners.set(runId, set);
    set.add(fn);
    return () => {
      set.delete(fn);
      if (!set.size) this.listeners.delete(runId);
    };
  }
  private dispatch(event: RunEvent) {
    this.listeners.get(event.runId)?.forEach((fn) => fn(event));
  }
  publish(runId: string, type: EventType, data: Data = {}) {
    const event = { id: randomUUID(), source: this.source, runId, type, data };
    this.dispatch(event);
    void this.publisher?.publish(channel, JSON.stringify(event)).catch(() => {});
  }
  close() {
    this.publisher?.disconnect();
    this.subscriber?.disconnect();
    this.listeners.clear();
  }
}
