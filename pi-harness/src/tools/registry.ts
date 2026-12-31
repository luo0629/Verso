import type { AgentTool } from '@earendil-works/pi-agent-core';
import { Failure } from '../common.js';
import {
  assertCatalog,
  checkDomainName,
  domainTool,
  type Catalog,
  type DomainRun,
  type DomainDeclaration,
} from './domain.js';

type Tool = AgentTool<any>;
type Source = 'local' | 'backend';

export class ToolRegistry {
  readonly tools: Tool[] = [];
  readonly executionTools: Tool[] = [];
  readonly sourceByName = new Map<string, Source>();
  readonly kind = new Map<string, DomainDeclaration['kind']>();
  readonly projectReads = new Set<string>();
  readonly deduplicateReads = new Set<string>();
  readonly remoteSchemas = new Map<string, Tool['parameters']>();

  constructor(opts: {
    run: DomainRun;
    catalog: Catalog;
    domainTools: readonly string[];
    reads: readonly string[];
    local: Tool[];
    delivery: string;
  }) {
    assertCatalog(opts.catalog);
    const allowed = new Set<string>();
    for (const name of opts.domainTools) {
      checkDomainName(name, allowed);
      allowed.add(name);
    }
    for (const entry of opts.catalog.tools) {
      if (opts.local.some((t) => t.name === entry.name)) throw new Failure('DUPLICATE_TOOL');
      if (!allowed.has(entry.name)) continue;
      if (entry.kind === 'project_read') {
        if (!opts.reads.includes(entry.name)) continue;
        this.projectReads.add(entry.name);
      }
      if (entry.deduplicateReads) this.deduplicateReads.add(entry.name);
      this.kind.set(entry.name, entry.kind);
      this.add(domainTool(entry, opts.run), 'backend', true);
    }
    for (const tool of opts.local) this.add(tool, 'local', tool.name === opts.delivery);
  }

  private add(tool: Tool, source: Source, remote: boolean) {
    if (this.sourceByName.has(tool.name)) throw new Failure('DUPLICATE_TOOL');
    this.sourceByName.set(tool.name, source);
    this.tools.push(tool);
    // Only Python validates these arguments. Pi must not coerce, fill or strip fields.
    if (remote) this.remoteSchemas.set(tool.name, tool.parameters);
    this.executionTools.push(
      remote ? { ...tool, parameters: { type: 'object', additionalProperties: true } } : tool,
    );
  }
}
