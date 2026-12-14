import { after, before, describe, it } from 'node:test';
import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import { createInterface } from 'node:readline';
import { fileURLToPath } from 'node:url';
import { dirname, join } from 'node:path';

const __dirname = dirname(fileURLToPath(import.meta.url));
const rootDir = dirname(__dirname);
const helperPath = join(rootDir, 'helper', 'cua_linux_helper.py');

class HelperRpc {
  constructor() {
    this.seq = 0;
    this.pending = new Map();
    this.stderrChunks = [];
    this.proc = spawn('python3', ['-u', helperPath], {
      stdio: ['pipe', 'pipe', 'pipe'],
    });
    this.proc.stderr.on('data', (chunk) => {
      this.stderrChunks.push(chunk.toString('utf8'));
    });
    const rl = createInterface({ input: this.proc.stdout });
    rl.on('line', (line) => {
      let msg;
      try {
        msg = JSON.parse(line);
      } catch (err) {
        for (const { reject } of this.pending.values()) {
          reject(new Error(`Invalid JSONL from helper: ${line} (${err.message})`));
        }
        this.pending.clear();
        return;
      }
      const entry = this.pending.get(msg.id);
      if (!entry) return;
      this.pending.delete(msg.id);
      if (msg.error) entry.reject(Object.assign(new Error(`${msg.error.code}: ${msg.error.message}`), { code: msg.error.code }));
      else entry.resolve(msg.result);
    });
  }

  request(method, params = {}) {
    const id = `req-${++this.seq}`;
    return new Promise((resolve, reject) => {
      const timer = setTimeout(() => {
        this.pending.delete(id);
        reject(new Error(`Timeout waiting for ${method}`));
      }, 10_000);
      this.pending.set(id, {
        resolve: (val) => {
          clearTimeout(timer);
          resolve(val);
        },
        reject: (err) => {
          clearTimeout(timer);
          reject(err);
        },
      });
      this.proc.stdin.write(`${JSON.stringify({ id, method, params })}\n`);
    });
  }

  async close() {
    if (this.proc.exitCode !== null) return this.proc.exitCode;
    this.proc.stdin.write('{"type":"close"}\n');
    this.proc.stdin.end();
    return await new Promise((resolve, reject) => {
      const timer = setTimeout(() => {
        this.proc.kill('SIGKILL');
        reject(new Error('Helper did not exit cleanly'));
      }, 5000);
      this.proc.once('exit', (code) => {
        clearTimeout(timer);
        resolve(code);
      });
    });
  }
}

describe('cua_linux_helper JSONL protocol', () => {
  let rpc;
  let selectedApp;
  let selectedWindow;

  before(() => {
    rpc = new HelperRpc();
  });

  after(async () => {
    if (rpc) {
      const code = await rpc.close();
      assert.equal(code, 0, `Expected exit code 0, stderr: ${rpc.stderrChunks.join('')}`);
    }
  });

  it('permissionStatus returns valid closed-union CuaSystemPermissionState', async () => {
    const status = await rpc.request('permissionStatus');
    assert.equal(status.platform, 'windows');
    assert.ok(status.sessionLocked === false || status.sessionLocked === true || status.sessionLocked === null);
    assert.equal(typeof status.captureAvailable, 'boolean');
    assert.equal(typeof status.elevated, 'boolean');
    assert.equal(status.helper.name, 'dsh-cua-linux');
    assert.ok(typeof status.helper.path === 'string' && status.helper.path.endsWith('cua_linux_helper.py'));
  });

  it('getCapabilities returns permissions and sessionLocked', async () => {
    const caps = await rpc.request('getCapabilities');
    assert.equal(typeof caps.permissions.accessibility, 'boolean');
    assert.equal(typeof caps.permissions.screenRecording, 'boolean');
    assert.ok(caps.sessionLocked === false || caps.sessionLocked === true || caps.sessionLocked === null);
  });

  it('listApps and findApps return valid NativeAppsResult / AppsResult entries', async () => {
    const apps = await rpc.request('listApps');
    assert.ok(Array.isArray(apps));
    assert.ok(apps.length >= 1, 'Expected at least one running window app in niri');
    for (const app of apps) {
      assert.ok(typeof app.id === 'string' && app.id.length > 0);
      assert.ok(app.identity === null || (typeof app.identity === 'string' && app.identity.length > 0));
      assert.equal(typeof app.name, 'string');
      assert.equal(app.isRunning, true);
    }

    const found = await rpc.request('findApps', { query: null, maxAppMatches: 10 });
    assert.ok(Array.isArray(found));
    assert.ok(found.length >= 1 && found.length <= 10);
    for (const item of found) {
      assert.ok(typeof item.id === 'string' && item.id.length > 0);
      assert.equal(typeof item.displayName, 'string');
      assert.equal(typeof item.isRunning, 'boolean');
    }
  });

  it('getApp resolves running app with 64-hex authorization id and valid icon', async () => {
    const apps = await rpc.request('listApps');
    const target = apps.find((a) => a.id.includes('dsh') || a.name.toLowerCase().includes('deepseek')) ?? apps[0];
    const res = await rpc.request('getApp', { selector: target.id });
    assert.ok(typeof res.appHandle === 'string' && res.appHandle.length > 0);
    assert.equal(typeof res.name, 'string');
    assert.equal(res.running, true);
    assert.match(res.authorization.id, /^[a-f0-9]{64}$/);
    if (res.authorization.attributes) {
      assert.equal(Object.hasOwn(res.authorization.attributes, 'cua.id'), false);
    }
    if (res.applicationIcon !== undefined) {
      assert.ok(res.applicationIcon.length <= 65536);
      assert.match(res.applicationIcon, /^data:image\/png;base64,[A-Za-z0-9+/]+={0,2}$/);
    }
    selectedApp = res;
  });

  it('listWindows and getState return matching bounds, appHandle, and windowId', async () => {
    assert.ok(selectedApp);
    const windows = await rpc.request('listWindows', { appHandle: selectedApp.appHandle });
    assert.ok(Array.isArray(windows) && windows.length >= 1);
    for (const w of windows) {
      assert.ok(typeof w.windowId === 'string' && w.windowId.length > 0);
      assert.equal(typeof w.title, 'string');
      assert.ok(w.bounds.width > 0 && w.bounds.height > 0);
      assert.equal(typeof w.isOnScreen, 'boolean');
    }
    selectedWindow = windows[0];

    const appState = await rpc.request('getState', {
      appHandle: selectedApp.appHandle,
      maxElements: 100,
      maxDepth: 5,
    });
    assert.equal(appState.appHandle, selectedApp.appHandle);
    assert.equal(appState.windowId, null);
    assert.ok(typeof appState.snapshotId === 'string' && appState.snapshotId.length > 0);
    assert.equal(typeof appState.tree, 'string');

    const winState = await rpc.request('getState', {
      appHandle: selectedApp.appHandle,
      windowId: selectedWindow.windowId,
      maxElements: 100,
      maxDepth: 5,
    });
    assert.equal(winState.appHandle, selectedApp.appHandle);
    assert.equal(winState.windowId, selectedWindow.windowId);
    assert.ok(typeof winState.snapshotId === 'string' && winState.snapshotId.length > 0);
  });

  it('screenshot captures valid canonical PNG matching window bounds', async () => {
    assert.ok(selectedApp && selectedWindow);
    const shot = await rpc.request('screenshot', {
      appHandle: selectedApp.appHandle,
      windowId: selectedWindow.windowId,
    });
    assert.equal(shot.mimeType, 'image/png');
    assert.equal(shot.windowId, selectedWindow.windowId);
    assert.ok(shot.pixelWidth > 0 && shot.pixelHeight > 0);
    assert.equal(shot.bounds.width, selectedWindow.bounds.width);
    assert.equal(shot.bounds.height, selectedWindow.bounds.height);
    assert.ok(shot.coordinateSpace === 'window-pixels' || shot.coordinateSpace === 'window-points');

    const buf = Buffer.from(shot.data, 'base64');
    assert.equal(buf.toString('base64'), shot.data);
    // PNG signature + IHDR width/height check
    assert.equal(buf.subarray(0, 8).toString('hex'), '89504e470d0a1a0a');
    assert.equal(buf.readUInt32BE(16), shot.pixelWidth);
    assert.equal(buf.readUInt32BE(20), shot.pixelHeight);
  });

  it('applicationIcons resolves valid PNG data URLs and skips missing paths', async () => {
    const paths = ['/nonexistent/does-not-exist.png'];
    if (selectedApp?.authorization?.iconPath) {
      paths.unshift(selectedApp.authorization.iconPath);
    }
    const icons = await rpc.request('applicationIcons', { paths });
    assert.equal(Object.hasOwn(icons, '/nonexistent/does-not-exist.png'), false);
    if (selectedApp?.authorization?.iconPath && icons[selectedApp.authorization.iconPath]) {
      const url = icons[selectedApp.authorization.iconPath];
      assert.ok(url.length <= 65536);
      assert.match(url, /^data:image\/png;base64,[A-Za-z0-9+/]+={0,2}$/);
    }
  });

  it('getHeldInputs, releaseHeldInputs, and unsupported method behave cleanly', async () => {
    const held = await rpc.request('getHeldInputs');
    assert.deepEqual(held, []);
    const released = await rpc.request('releaseHeldInputs');
    assert.deepEqual(released, []);

    await assert.rejects(
      () => rpc.request('noSuchMethod'),
      (err) => err.code === 'UNSUPPORTED_METHOD',
    );
  });
});
