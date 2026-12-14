import { createRequire } from 'node:module';
import { pathToFileURL } from 'node:url';

const require = createRequire(import.meta.url);

function candidatePaths() {
  return [
    process.env.DSH_INSTALL_DIR,
    '/usr/lib/deepseek-harness-desktop/resources/app.asar/dsh/node_modules',
    process.env.DSH_PROFILE_DIR,
    process.cwd(),
  ].filter(Boolean);
}

/**
 * Resolve and dynamically import a DSH runtime module, supporting Electron ASAR installations.
 * @param {string} specifier Package or subpath specifier.
 * @returns {Promise<Record<string, any>>} Imported module namespace.
 */
export async function importDshModule(specifier) {
  try {
    return await import(specifier);
  } catch {
    const resolved = require.resolve(specifier, { paths: candidatePaths() });
    return await import(pathToFileURL(resolved).href);
  }
}

/**
 * Load all DSH runtime dependencies needed by `dsh-cua-linux`.
 */
export async function loadDshModules() {
  // Import sequentially: Node 24 throws ERR_REQUIRE_ESM_RACE_CONDITION when CJS schemastery
  // requires ESM cosmokit concurrently alongside ESM dsh-cua imports via Promise.all.
  const cuaMod = await importDshModule('@deepseek-ai/dsh-cua');
  const cuaConfigMod = await importDshModule('@deepseek-ai/dsh-cua/config');
  const cuaGuidanceMod = await importDshModule('@deepseek-ai/dsh-cua/guidance');
  const cuaNativeMod = await importDshModule('@deepseek-ai/dsh-cua/native-client');
  const schemaMod = await importDshModule('@deepseek-ai/schemastery');
  return {
    installCua: cuaMod.installCua,
    CuaConfigFields: cuaConfigMod.CuaConfigFields,
    COMMON_GUIDANCE: cuaGuidanceMod.COMMON_GUIDANCE,
    PLATFORM_INPUT_NOTES: cuaGuidanceMod.PLATFORM_INPUT_NOTES,
    NativeError: cuaNativeMod.NativeError,
    Schema: schemaMod.default ?? schemaMod,
  };
}
