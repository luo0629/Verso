import { expect, test } from 'vitest';
import { AGENT_PACKAGES, freezeAgentSkills, getAgentPackage } from '../src/packages/index.js';
import { parseSkill, skillTool, loadSkill } from '../src/packages/skills-loader.js';
import { sha256 } from '../src/common.js';

test('all five profiles and eleven packaged skills have immutable normalized identities', () => {
  const names = new Set<string>();
  expect(Object.keys(AGENT_PACKAGES)).toHaveLength(5);
  for (const name of Object.keys(AGENT_PACKAGES)) {
    const manifest = freezeAgentSkills(name, 'storyboard', 'CHECK_DIRECTOR', { performance: true });
    expect(Object.isFrozen(manifest)).toBe(true);
    for (const entry of manifest) {
      expect(Object.isFrozen(entry)).toBe(true);
      names.add(entry.name);
      const text = loadSkill(name, manifest, entry.name);
      expect(sha256(text)).toBe(entry.sha256);
      expect(parseSkill(entry.name, text.replaceAll('\n', '\r\n')).sha256).toBe(entry.sha256);
    }
  }
  expect(names.size).toBe(11);
  expect(() => getAgentPackage('__proto__')).toThrow();
});
test('load_skill checks frozen names, path safety and content tampering', async () => {
  const manifest = freezeAgentSkills('director', 'storyboard', 'CHECK_DIRECTOR');
  const tool = skillTool('director', manifest);
  for (const name of ['../../secret', 'art-direction', 'unknown'])
    await expect(tool.execute('1', { name })).rejects.toThrow('SKILL_DENIED');
  const name = 'storyboard-repair';
  const tampered = manifest.map((s) => ({ ...s, sha256: '0'.repeat(64) }));
  await expect(skillTool('director', tampered).execute('1', { name })).rejects.toThrow(
    'SKILL_HASH_MISMATCH',
  );
  expect((await tool.execute('1', { name })).content[0]).toMatchObject({
    text: expect.stringContaining('issues_truncated'),
  });
});
test.each(['', 'x'.repeat(1025), '好'.repeat(6000)])('validates frontmatter limits', (description) => {
  expect(() => parseSkill('test', '---\nname: test\ndescription: ' + description + '\n---\nx')).toThrow();
  expect(() => parseSkill('bad', '---\nname: test\ndescription: ok\n---\nx')).toThrow();
});
