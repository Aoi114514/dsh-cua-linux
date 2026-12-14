import { describe, it } from 'node:test';
import assert from 'node:assert/strict';
import { createRequire } from 'node:module';
import { pathToFileURL } from 'node:url';

const require = createRequire(import.meta.url);
const candidatePaths = [
  process.env.DSH_INSTALL_DIR,
  '/usr/lib/deepseek-harness-desktop/resources/app.asar/dsh/node_modules',
].filter(Boolean);

async function imp(spec) {
  try {
    return await import(spec);
  } catch {
    return await import(pathToFileURL(require.resolve(spec, { paths: candidatePaths })).href);
  }
}

describe('dsh-cua-linux Host installCua + cuaAccess integration', () => {
  it('mounts computerUse, registers cuaAccess, and serves systemStatus & applications', async () => {
    const { Context } = await imp('@deepseek-ai/cordis');
    const computerUseMod = await imp('@deepseek-ai/dsh-computer-use');
    const subprocessMod = await imp('@deepseek-ai/dsh-subprocess-local');
    const cuaLinux = await import('../index.js');

    const registeredTools = new Map();
    const ctx = new Context();

    ctx.provide('tools', {
      register(def) {
        registeredTools.set(def.name, def);
        return () => registeredTools.delete(def.name);
      },
    });
    ctx.provide('systemPrompt', {
      getSectionOrder: () => 50,
      section: () => () => {},
      registerSection: () => () => {},
      register: () => () => {},
    });
    ctx.provide('agents', {
      get: () => undefined,
      turnBoundaryOf: () => ({ openTurnStartSeq: null, lastTurn: 0 }),
    });

    try {
      const computerUsePlugin = computerUseMod.default ?? computerUseMod;
      const subprocessPlugin = subprocessMod.default ?? subprocessMod;
      await ctx.plugin(computerUsePlugin);
      await ctx.plugin(subprocessPlugin);
      await ctx.plugin(cuaLinux, cuaLinux.Config({ agentPreset: false }));

      const cuaAccess = ctx.get('cuaAccess');
      assert.ok(cuaAccess, 'Expected ctx.cuaAccess to be registered');

      const sys = await cuaAccess.systemStatus();
      assert.equal(sys.platform, 'windows');
      assert.equal(typeof sys.captureAvailable, 'boolean');
      assert.equal(sys.helper.name, 'dsh-cua-linux');

      const sysInput = cuaAccess.systemInputConfiguration();
      assert.equal(typeof sysInput.writable, 'boolean');

      const apps = await cuaAccess.applications();
      assert.ok(Array.isArray(apps.allowedApps));
      assert.ok(Array.isArray(apps.blockedApps));

      const icons = await cuaAccess.applicationIcons();
      assert.deepEqual(icons, {});

      assert.ok(registeredTools.has('cua'), `Expected raw cua tool, got: ${[...registeredTools.keys()].join(', ')}`);
    } finally {
      await ctx.fiber.dispose();
    }
  });
});
