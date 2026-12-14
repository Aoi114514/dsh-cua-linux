export const PLATFORM_GUIDANCE =
  'Linux (Wayland / niri): accessibility tree operations are available at window level via AT-SPI2 when exposed by the target application. Simulated pointer and keyboard input operate at window level using virtual /dev/uinput devices after focusing the target window. Supported modifiers: ctrl, alt, shift, win. control is an alias for ctrl.';

const methodDetails = new Map([
  [
    'cua.listApps',
    'Linux aggregates running applications from open windows on the niri Wayland compositor.',
  ],
  [
    'cua.getApp',
    'Pass an exact id from listApps or findApps, a .desktop entry id, an app_id, a decimal pid, or an existing executable path. After consent, applications with isRunning: false are launched.',
  ],
  [
    'cua.findApps',
    'Linux searches running windows and installed .desktop application entries. An absolute executable path can also be queried directly.',
  ],
  [
    'app.launch',
    'A single-instance application may activate its existing window rather than spawning a second process.',
  ],
  [
    'getAccessibilityTree',
    'Set maxElements (1..10000) and maxDepth (1..100). Linux traverses AT-SPI2 for the target application or window. Some Wayland or Electron windows may expose limited or empty AT-SPI2 trees (hasUnreadableElements: true); in that case, capture a screenshot() and interact using pixel or relative coordinates.',
  ],
  [
    'listActions',
    'Actions expose AT-SPI2 Action names (such as "click", "press", "activate", or "toggle") alongside supported value/text capabilities.',
  ],
  [
    'typeText',
    'Type literal text at the focused window. ASCII text is typed via virtual uinput keyboard events; non-ASCII text (such as CJK) is delivered via Wayland clipboard (wl-copy) + Ctrl+V.',
  ],
  [
    'paste',
    'Write text or HTML to the Wayland clipboard via wl-copy and send Ctrl+V to the focused target window.',
  ],
]);

const backgroundInputNotes = `Linux/niri notes:
- Window screenshots capture the explicit window directly via niri IPC without needing to raise it.
- AT-SPI2 actions (invoke, setValue, performAction) do not move the pointer when exposed by the app.
- Pointer and keyboard events focus the target window via niri and dispatch virtual /dev/uinput events.`;

/**
 * Build Linux/niri CUA guidance for the Host model instructions.
 * @param {string} commonGuidance `COMMON_GUIDANCE` from `@deepseek-ai/dsh-cua/guidance`.
 * @param {string} platformInputPlaceholder `PLATFORM_INPUT_NOTES` placeholder.
 * @param {boolean} _systemInput Whether explicit system input is permitted.
 * @returns {string}
 */
export function buildLinuxGuidance(commonGuidance, platformInputPlaceholder, _systemInput) {
  const catalog = `${PLATFORM_GUIDANCE}

${commonGuidance
    .replace(
      /^CuaAppInfo = .*$/m,
      '$& Linux application IDs are opaque selectors. Pass the returned id, identity, or String(pid) unchanged to cua.getApp.',
    )
    .replace(/^- ([\w.]+)\(.*$/gm, (entry, method) => {
      const detail = methodDetails.get(method);
      if (!detail) return entry;
      if (method === 'getAccessibilityTree' || method === 'typeText' || method === 'paste') {
        return `${entry.replace(/ — .*$/, '')} — ${detail}`;
      }
      return `${entry} ${detail}`;
    })}`;

  return catalog.replace(platformInputPlaceholder, `${backgroundInputNotes}\n\n`);
}
