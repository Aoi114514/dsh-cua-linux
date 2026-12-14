# dsh-cua-linux

Native Linux Wayland (`niri`) backend for DeepSeek Harness built-in Computer Use (`@deepseek-ai/dsh-cua`).

## Capabilities

- Registers the sole `computerUse` provider slot via `installCua()`, enabling the built-in **自动电脑操作 / Computer Use** (`ui-cua`) settings page, `cuaAccess` RPC service, per-application authorization prompts, saved grants, and `cua` / `cua_run_code` tools.
- **App & Window Discovery**: Enumerates running windows via `niri` IPC (`$NIRI_SOCKET` / `niri msg`), installed `.desktop` entries, and Freedesktop icon themes.
- **Window Screenshots**: Captures individual windows cleanly in the background via `niri` `ScreenshotWindow` (with text-clipboard preservation) or `grim` fallback.
- **Accessibility Tree**: Reads window-level accessibility trees and invokes `Action` / `EditableText` / `Value` / `Text` interfaces via AT-SPI2 (`gi.repository.Atspi`).
- **Input Control**: Emulates virtual pointer (`ABS_X`/`ABS_Y`, clicks, scroll, drag) and keyboard events via `/dev/uinput` (`evdev.UInput`), plus clipboard paste via `wl-copy`.

## Prerequisites

- **Compositor**: `niri` Wayland session (`$NIRI_SOCKET` / `niri`)
- **CLI utilities**: `niri`, `grim`, `wl-copy`, `wl-paste`
- **Permissions**: Read/write access to `/dev/uinput` (e.g., membership in the `input` group with udev permissions)
- **Python 3**: `evdev`, `Pillow` (`PIL`), `numpy`, and `PyGObject` (`gi` with `Atspi 2.0`, `GdkPixbuf 2.0`)

## Installation

Install in DeepSeek Harness via **Plugins → Add plugin** or the CLI:

- **GitHub release tarball**:

  ```sh
  dsh plugin add https://github.com/Aoi114514/dsh-cua-linux/releases/latest/download/dsh-cua-linux-0.1.1.tgz
  ```

- **GitHub repository specifier**:

  ```sh
  dsh plugin add github:Aoi114514/dsh-cua-linux
  ```

- **Local directory checkout**:

  ```sh
  git clone https://github.com/Aoi114514/dsh-cua-linux.git
  dsh plugin add /path/to/dsh-cua-linux
  ```

For Desktop profiles, add `--profile desktop` (or select **Plugins → Add plugin** inside the Desktop app).

## Known Limitations

- The built-in `@deepseek-ai/dsh-cua` UI (`cuaAccess.systemStatus()`) only accepts `'darwin'` or `'windows'` in its closed `CuaSystemPermissionState` schema (`access.ts`). Therefore `permissionStatus` reports `platform: 'windows'` (with `sessionLocked`, `captureAvailable`, and Linux helper metadata) so the built-in settings page operates natively without schema errors, while `getCapabilities()` reports `platform: 'linux'`.
- Because `@deepseek-ai/dsh-cua`'s client provider lookup only recognizes the built-in macOS and Windows packages, a startup failure of `cuaAccess.systemStatus()` falls back to the generic `System permissions` error view in **Plugins → Computer use**.
- `/dev/uinput` write permission is checked lazily when the first pointer or keyboard action runs (returning `PERMISSION_DENIED` if inaccessible) rather than upfront in `permissionStatus`.
- Pointer and keyboard inputs focus the target window via `niri` before dispatching `/dev/uinput` events.
- Applications that do not expose an AT-SPI2 tree (e.g., Electron apps launched without renderer accessibility) fall back to window screenshots + coordinate-based actions.

## Development & Testing

```sh
npm run check
npm test
```

## License

MIT
