import { Readable } from 'node:stream';

let REMOTE_BASE = String(process.env.MUSICDL_REMOTE || '').replace(/\/+$/, '');

export function setRemoteBase(base) {
  REMOTE_BASE = String(base || '').replace(/\/+$/, '');
}

export function getRemoteBase() {
  return REMOTE_BASE;
}

export function isRemoteEnabled() {
  return Boolean(REMOTE_BASE);
}

// Calls a remote MusicDL Web API. Pass `raw: true` to get the Response instead of parsed JSON.
export async function remoteRequest(pathname, { method = 'GET', body, headers = {}, signal, raw = false } = {}) {
  if (!REMOTE_BASE) throw new Error('MUSICDL_REMOTE 未配置');
  const url = `${REMOTE_BASE}${pathname}`;
  const opts = { method, headers: { ...headers }, signal };
  if (body !== undefined) {
    opts.headers['Content-Type'] = 'application/json';
    opts.body = typeof body === 'string' ? body : JSON.stringify(body);
  }
  const resp = await fetch(url, opts);
  if (raw) return resp;
  const text = await resp.text();
  let data = null;
  try { data = JSON.parse(text); } catch {}
  return { status: resp.status, ok: resp.ok, data, text };
}

// Pipes a remote NDJSON response to the local response, optionally transforming each event.
export async function proxyNdjson(pathname, body, req, res, transform) {
  const controller = new AbortController();
  const onClose = () => { if (!res.writableFinished) controller.abort(); };
  res.on('close', onClose);
  try {
    const upstream = await remoteRequest(pathname, { method: 'POST', body, signal: controller.signal, raw: true });
    res.status(200);
    res.setHeader('Content-Type', 'application/x-ndjson; charset=utf-8');
    res.setHeader('Cache-Control', 'no-store');
    res.setHeader('X-Accel-Buffering', 'no');
    res.flushHeaders?.();
    if (!upstream.ok || !upstream.body) {
      res.write(`${JSON.stringify({ type: 'fatal', error: `远端搜索失败：HTTP ${upstream.status}` })}\n`);
      res.end();
      return;
    }
    const decoder = new TextDecoder();
    let buf = '';
    const handleLine = (line) => {
      const raw = line.trim();
      if (!raw) return;
      let evt;
      try { evt = JSON.parse(raw); } catch { return; }
      if (transform) transform(evt);
      if (!res.writableEnded) res.write(`${JSON.stringify(evt)}\n`);
    };
    try {
      for await (const chunk of upstream.body) {
        buf += decoder.decode(chunk, { stream: true });
        let idx;
        while ((idx = buf.indexOf('\n')) >= 0) {
          handleLine(buf.slice(0, idx));
          buf = buf.slice(idx + 1);
        }
      }
      buf += decoder.decode();
      handleLine(buf);
    } catch (err) {
      if (!controller.signal.aborted) {
        res.write(`${JSON.stringify({ type: 'fatal', error: `远端搜索中断：${err.message || err}` })}\n`);
      }
    }
    res.end();
  } catch (err) {
    if (!res.headersSent) res.status(502).json({ error: `远端搜索失败：${err.message || err}` });
    else res.end();
  } finally {
    res.off('close', onClose);
  }
}

// Streams a remote audio/cover response to the local response, forwarding status and range headers.
export async function proxyBinary(req, res, pathname, { headers = {}, timeoutMs = 8000 } = {}) {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs);
  const onClose = () => { if (!res.writableFinished) controller.abort(); };
  res.on('close', onClose);
  try {
    const upstream = await remoteRequest(pathname, { headers, signal: controller.signal, raw: true });
    clearTimeout(timer);
    if (!upstream.ok && upstream.status !== 206) {
      if (upstream.body) await upstream.body.cancel().catch(() => {});
      res.status(upstream.status === 404 ? 404 : 502).json({ error: `远端媒体请求失败：HTTP ${upstream.status}` });
      return;
    }
    res.status(upstream.status);
    for (const h of ['content-type', 'content-length', 'content-range', 'accept-ranges', 'cache-control']) {
      const val = upstream.headers.get(h);
      if (val) res.setHeader(h, val);
    }
    if (!upstream.body) { res.end(); return; }
    const stream = Readable.fromWeb(upstream.body);
    stream.on('error', () => { if (!res.writableEnded) res.end(); });
    stream.pipe(res);
  } catch (err) {
    clearTimeout(timer);
    if (!res.headersSent) {
      res.status(502).json({ error: `远端媒体代理失败：${err.name === 'AbortError' ? '远端响应超时' : err.message || err}` });
    }
  } finally {
    res.off('close', onClose);
  }
}
