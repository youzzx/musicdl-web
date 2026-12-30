import { spawn } from 'node:child_process';
import fs from 'node:fs';
import path from 'node:path';
import net from 'node:net';

const DEFAULT_PORT = Number(process.env.MUSICDL_BACKEND_PORT || 8701);

function portOpen(port, host = '127.0.0.1') {
  return new Promise((resolve) => {
    const sock = net.connect({ port, host });
    const done = (val) => { sock.destroy(); resolve(val); };
    sock.setTimeout(400);
    sock.once('connect', () => done(true));
    sock.once('timeout', () => done(false));
    sock.once('error', () => done(false));
  });
}

function findPython(repoRoot) {
  const candidates = [
    process.env.MUSICDL_PYTHON,
    path.join(repoRoot, '..', '.tools', 'python', 'python.exe'),
  ].filter(Boolean);
  for (const p of candidates) {
    try { if (fs.existsSync(p)) return p; } catch {}
  }
  const dshPy = path.join(process.env.USERPROFILE || '', '.dsh', 'dsh-runtimes', 'dsh-primary-runtime', 'dependencies', 'python', 'python.exe');
  try { if (fs.existsSync(dshPy)) return dshPy; } catch {}
  return 'python';
}

// Starts the bundled Python MusicDL backend (extracted from the 2.0 image) if it is not already running.
export async function startLocalBackend({ repoRoot, outputDir, cacheDir, log, port = DEFAULT_PORT } = {}) {
  const base = `http://127.0.0.1:${port}`;
  if (await portOpen(port)) {
    log?.(`本地搜索后端已在 ${base} 运行`);
    return { base, child: null };
  }
  const backendDir = path.join(repoRoot, 'backend');
  const serverPy = path.join(backendDir, 'server.py');
  if (!fs.existsSync(serverPy)) {
    throw new Error(`未找到本地搜索后端：${serverPy}`);
  }
  const pylibs = path.join(repoRoot, '..', '.pylibs');
  const python = findPython(repoRoot);
  const env = {
    ...process.env,
    PYTHONPATH: fs.existsSync(pylibs) ? pylibs : (process.env.PYTHONPATH || ''),
    MUSICDL_HOST: '127.0.0.1',
    MUSICDL_PORT: String(port),
    MUSICDL_OUTPUT: outputDir,
    MUSICDL_CACHE: cacheDir,
    MUSICDL_SEARCH_TIMEOUT: process.env.MUSICDL_SEARCH_TIMEOUT || '180',
    MUSICDL_PLAYLIST_TRACK_TIMEOUT: process.env.MUSICDL_PLAYLIST_TRACK_TIMEOUT || '180',
    SOULSEEK_ENABLED: '0',
    PYTHONUNBUFFERED: '1',
  };
  const child = spawn(python, ['server.py'], {
    cwd: backendDir,
    env,
    stdio: ['ignore', 'pipe', 'pipe'],
    windowsHide: true,
  });
  let stderrTail = '';
  child.stdout?.on('data', (d) => { log?.(`[backend] ${String(d).trim()}`); });
  child.stderr?.on('data', (d) => {
    const text = String(d);
    stderrTail = (stderrTail + text).slice(-4000);
    log?.(`[backend] ${text.trim()}`);
  });
  child.on('exit', (code, signal) => {
    log?.(`[backend] 退出 code=${code} signal=${signal}`);
  });

  const deadline = Date.now() + 20000;
  while (Date.now() < deadline) {
    if (child.exitCode !== null) {
      throw new Error(`本地搜索后端启动失败（exit ${child.exitCode}）：${stderrTail.slice(-500)}`);
    }
    try {
      const resp = await fetch(`${base}/api/health`, { signal: AbortSignal.timeout(1500) });
      if (resp.ok) {
        const data = await resp.json();
        if (data?.ready) {
          log?.(`本地搜索后端已就绪 ${base}（sources=${data.sources}）`);
          return { base, child };
        }
      }
    } catch {}
    await new Promise((r) => setTimeout(r, 300));
  }
  try { child.kill(); } catch {}
  throw new Error(`本地搜索后端启动超时：${stderrTail.slice(-500)}`);
}
