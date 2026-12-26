import { cp, glob } from 'node:fs/promises';
import { join } from 'node:path';
for await (const file of glob('packages/*/skills/*/SKILL.md', { cwd: 'src' })) {
  await cp(join('src', file), join('dist', file));
}
