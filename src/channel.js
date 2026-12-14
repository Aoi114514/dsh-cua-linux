import { PassThrough, Writable } from 'node:stream';

/**
 * Create a NativeChannel wrapper around a managed Python helper subprocess.
 */
class LinuxChannel {
  /**
   * @param {object} owner Subprocess provider (`ctx.subprocess`).
   * @param {object} config NativeClientConfig.
   * @param {string} pythonPath Python 3 executable path or name.
   * @param {new (code: string, message: string, options?: ErrorOptions) => Error} NativeError
   * @param {(channel: LinuxChannel) => void} onRemove Cleanup callback when channel closes.
   */
  constructor(owner, config, pythonPath, NativeError, onRemove) {
    this.NativeError = NativeError;
    this.onRemove = onRemove;
    this.closing = false;
    this.closeTimer = undefined;
    this.stdout = new PassThrough();

    const argv = [
      pythonPath,
      '-u',
      config.helperPath,
      '--timeout-ms',
      String(config.timeoutMs),
      '--ax-timeout-ms',
      String(config.axTimeoutMs),
      '--screenshot-timeout-ms',
      String(config.screenshotTimeoutMs),
      '--text-interval-ms',
      String(config.textEventIntervalMs),
      '--max-click-hold-ms',
      String(config.maxClickHoldMs),
    ];

    this.handle = owner.subprocess.spawn({
      argv,
      cwd: config.cwd,
      graceMs: config.graceMs,
      stdio: {
        stdin: 'pipe',
        stdout: 'pipe',
        stderr: { maxBytes: 65_536 },
      },
    });

    const childStdin = this.handle.stdin;
    const childStdout = this.handle.stdout;

    if (!childStdin || !childStdout) {
      throw new NativeError('NATIVE_IO', 'Linux CUA helper failed to open piped stdin/stdout');
    }

    childStdout.on('data', (chunk) => {
      if (!this.stdout.destroyed) {
        this.stdout.write(chunk);
      }
    });
    childStdout.on('error', (error) => {
      if (!this.stdout.destroyed) {
        this.stdout.destroy(error);
      }
    });
    childStdout.on('end', () => {
      if (!this.stdout.destroyed) {
        this.stdout.end();
      }
    });
    childStdout.on('close', () => {
      if (!this.stdout.destroyed) {
        this.stdout.destroy();
      }
    });

    this.stdin = new Writable({
      write: (chunk, encoding, callback) => {
        if (this.closing || childStdin.destroyed) {
          callback(new NativeError('NATIVE_CLOSED', 'Native connection is closing'));
          return;
        }
        try {
          childStdin.write(chunk, encoding, callback);
        } catch (error) {
          callback(error instanceof Error ? error : new Error(String(error)));
        }
      },
      final: (callback) => {
        this.close();
        callback();
      },
      destroy: (error, callback) => {
        this.close();
        callback(error);
      },
    });

    this.stdin.on('error', () => {});
    this.stdout.on('error', () => {});
    childStdin.on('error', () => {});

    this.graceMs = Math.max(100, Number(config.graceMs) || 3000);
    this.closedPromise = this.waitInternal();
    this.closedPromise.catch(() => {});

    this.done = this.watchDone();
    this.done.catch(() => {});
  }

  async watchDone() {
    try {
      const outcome = await this.handle.done;
      if (this.closing) return;
      const stderrText = this.handle.collected?.stderr?.readFrom(0).text?.trim();
      const detail = stderrText ? `: ${stderrText.slice(-1000)}` : '';
      throw new this.NativeError(
        'NATIVE_EXITED',
        `Linux CUA helper exited (${String(outcome.exitCode)}, ${String(outcome.signal)})${detail}`,
      );
    } catch (error) {
      if (this.closing) return;
      if (error instanceof this.NativeError) throw error;
      const stderrText = this.handle.collected?.stderr?.readFrom(0).text?.trim();
      const message = error instanceof Error ? error.message : String(error);
      const detail = stderrText ? `\nHelper stderr:\n${stderrText.slice(-1000)}` : '';
      throw new this.NativeError('NATIVE_EXITED', `Linux CUA helper stopped: ${message}${detail}`, { cause: error });
    } finally {
      this.onRemove(this);
    }
  }

  async waitInternal() {
    try {
      await this.handle.done.catch(() => {});
      await this.handle.waitForExit().catch(() => {});
    } finally {
      clearTimeout(this.closeTimer);
      this.closeTimer = undefined;
      this.onRemove(this);
    }
  }

  close() {
    if (this.closing) return;
    this.closing = true;
    const childStdin = this.handle.stdin;
    try {
      if (childStdin && !childStdin.destroyed && childStdin.writable) {
        childStdin.write('{"type":"close"}\n');
        childStdin.end();
      }
    } catch {
      // Ignore write failures while tearing down.
    }
    if (!this.closeTimer) {
      this.closeTimer = setTimeout(() => {
        try {
          this.handle.terminate();
        } catch {
          // Ignore terminate failures if already exited.
        }
      }, this.graceMs);
    }
  }

  waitForClose() {
    this.close();
    return this.closedPromise;
  }
}

/**
 * Manages per-agent and control connections to the Python Linux CUA helper.
 */
export class LinuxNativeRuntime {
  /**
   * @param {string} pythonPath Python 3 interpreter path or command.
   * @param {new (code: string, message: string, options?: ErrorOptions) => Error} NativeError
   */
  constructor(pythonPath, NativeError) {
    this.pythonPath = pythonPath;
    this.NativeError = NativeError;
    this.channels = new Set();
  }

  connect(owner, config) {
    let channel;
    channel = new LinuxChannel(owner, config, this.pythonPath, this.NativeError, (target) => {
      this.channels.delete(target);
    });
    this.channels.add(channel);
    return channel;
  }

  async dispose() {
    const active = [...this.channels];
    for (const channel of active) {
      channel.close();
    }
    await Promise.allSettled(active.map((channel) => channel.waitForClose()));
    this.channels.clear();
  }
}
