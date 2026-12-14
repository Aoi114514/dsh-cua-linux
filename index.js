import { isAbsolute } from 'node:path';
import { fileURLToPath } from 'node:url';
import { loadDshModules } from './src/dsh-modules.js';
import { LinuxNativeRuntime } from './src/channel.js';
import { buildLinuxGuidance } from './src/guidance.js';

const {
  installCua,
  CuaConfigFields,
  COMMON_GUIDANCE,
  PLATFORM_INPUT_NOTES,
  NativeError,
  Schema,
} = await loadDshModules();

const CAPABILITIES = {
  platform: 'linux',
  methods: [
    'getCapabilities',
    'listApps',
    'findApps',
    'getApp',
    'launchApp',
    'activate',
    'show',
    'listWindows',
    'getState',
    'listActions',
    'getActionSchema',
    'performAction',
    'invoke',
    'mouseMove',
    'toggleMouse',
    'click',
    'setValue',
    'selectText',
    'typeText',
    'paste',
    'pressKey',
    'sendKeyEvent',
    'scroll',
    'drag',
    'screenshot',
  ],
  appLevelAccessibility: false,
  systemInput: false,
  keyboard: ['window'],
  browser: false,
  coordinateSpace: 'screenshot-pixels',
};

/** Loader identity of the Linux provider. */
export const name = 'cua-linux';

/** Services required by shared CUA execution and subprocess lifecycle. */
export const inject = ['computerUse', 'tools', 'systemPrompt', 'subprocess', 'agents'];

/** Validate platform configuration before launching the Python helper. */
export const Config = Schema.object({
  ...CuaConfigFields,
  pythonPath: Schema.string().min(1).default('python3'),
  timeoutMs: CuaConfigFields.timeoutMs.default(30_000),
  screenshotTimeoutMs: CuaConfigFields.screenshotTimeoutMs.default(15_000),
  axTimeoutMs: CuaConfigFields.axTimeoutMs.default(5_000),
});

/**
 * Install the Linux Wayland (niri) native CUA provider on the shared Computer Use slot.
 * @param {import('@deepseek-ai/cordis').Context} ctx Owning provider context.
 * @param {Record<string, any>} config Validated configuration.
 */
export async function apply(ctx, config) {
  if (process.platform !== 'linux') {
    throw new Error('dsh-cua-linux only supports Linux');
  }
  const helperPath =
    config.helperPath ?? fileURLToPath(new URL('./helper/cua_linux_helper.py', import.meta.url));
  if (!isAbsolute(helperPath)) {
    throw new Error('Linux CUA helperPath must be absolute');
  }

  const runtime = new LinuxNativeRuntime(config.pythonPath, NativeError);
  installCua(ctx, config, {
    helperPath,
    createChannel: (owner, native) => runtime.connect(owner, native),
    getGuidance: (_kind, systemInput) =>
      buildLinuxGuidance(COMMON_GUIDANCE, PLATFORM_INPUT_NOTES, systemInput),
    capabilities: CAPABILITIES,
    acceptsPidSelector: true,
    heldInputState: true,
    disposeNative: () => runtime.dispose(),
    permissionParameters: (_method, permission) => ({ permission }),
  });
}
