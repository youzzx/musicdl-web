import fs from 'node:fs';
import net from 'node:net';
import path from 'node:path';
import crypto from 'node:crypto';
import dns from 'node:dns/promises';

export const CONFIG_FILE_NAME = 'ai-config.json';

export const DEFAULT_CONFIG = {
  enabled: false,
  base_url: 'https://api.deepseek.com',
  api_key: '',
  model: 'deepseek-flash',
  target_lang: '中文',
  timeout: 90,
  translate_lyrics: true,
  embed_bilingual: true,
};

export const TARGET_LANGS = [
  '中文', 'English', '日本語', '한국어', 'Français', 'Deutsch',
  'Español', 'Русский', 'Português', 'Italiano', '繁體中文',
];

const PRIVATE_NETWORKS = new net.BlockList();
for (const [address, prefix, type] of [
  ['0.0.0.0', 8, 'ipv4'], ['10.0.0.0', 8, 'ipv4'], ['100.64.0.0', 10, 'ipv4'],
  ['127.0.0.0', 8, 'ipv4'], ['169.254.0.0', 16, 'ipv4'], ['172.16.0.0', 12, 'ipv4'],
  ['192.0.0.0', 24, 'ipv4'], ['192.0.2.0', 24, 'ipv4'], ['192.168.0.0', 16, 'ipv4'],
  ['198.18.0.0', 15, 'ipv4'], ['198.51.100.0', 24, 'ipv4'], ['203.0.113.0', 24, 'ipv4'],
  ['224.0.0.0', 4, 'ipv4'], ['240.0.0.0', 4, 'ipv4'],
  ['::', 128, 'ipv6'], ['::1', 128, 'ipv6'],
  ['fc00::', 7, 'ipv6'], ['fe80::', 10, 'ipv6'], ['ff00::', 8, 'ipv6'],
]) {
  PRIVATE_NETWORKS.addSubnet(address, prefix, type);
}

export function loadConfig(cacheDir) {
  const filePath = path.join(cacheDir, CONFIG_FILE_NAME);
  const cfg = { ...DEFAULT_CONFIG };
  try {
    const obj = JSON.parse(fs.readFileSync(filePath, 'utf8'));
    if (obj && typeof obj === 'object') {
      for (const k of Object.keys(DEFAULT_CONFIG)) {
        if (k in obj) cfg[k] = obj[k];
      }
    }
  } catch {
    // ignore missing or corrupt cache
  }
  return cfg;
}

export function saveConfig(cacheDir, obj) {
  const cfg = { ...DEFAULT_CONFIG };
  if (obj && typeof obj === 'object') {
    for (const k of Object.keys(DEFAULT_CONFIG)) {
      if (k in obj) cfg[k] = obj[k];
    }
  }
  cfg.enabled = Boolean(cfg.enabled);
  cfg.translate_lyrics = cfg.translate_lyrics !== false;
  cfg.embed_bilingual = cfg.embed_bilingual !== false;
  for (const k of ['base_url', 'api_key', 'model', 'target_lang']) {
    cfg[k] = String(cfg[k] || '').trim();
  }
  const t = Number(cfg.timeout);
  cfg.timeout = Number.isFinite(t) ? Math.max(10, Math.min(300, Math.floor(t))) : 90;
  if (!cfg.base_url) cfg.base_url = DEFAULT_CONFIG.base_url;
  if (!cfg.model) cfg.model = DEFAULT_CONFIG.model;
  if (!cfg.target_lang) cfg.target_lang = '中文';

  fs.mkdirSync(cacheDir, { recursive: true });
  const filePath = path.join(cacheDir, CONFIG_FILE_NAME);
  const tmp = `${filePath}.${process.pid}.${crypto.randomBytes(4).toString('hex')}.tmp`;
  try {
    fs.writeFileSync(tmp, JSON.stringify(cfg, null, 2), 'utf8');
    fs.renameSync(tmp, filePath);
  } catch (err) {
    try { fs.unlinkSync(tmp); } catch {}
    throw err;
  }
  return cfg;
}

export function isReady(cfg) {
  return Boolean(cfg && cfg.enabled && cfg.api_key && cfg.base_url);
}

export function isPrivateAddress(ip) {
  if (net.isIPv4(ip)) return PRIVATE_NETWORKS.check(ip, 'ipv4');
  if (net.isIPv6(ip)) {
    // IPv4-mapped IPv6 bypasses the IPv4 rules above; treat it as non-public.
    if (ip.toLowerCase().startsWith('::ffff:')) return true;
    return PRIVATE_NETWORKS.check(ip, 'ipv6');
  }
  return true;
}

export async function validateEndpointUrl(rawUrl) {
  const parsed = new URL(rawUrl);
  if (parsed.protocol !== 'http:' && parsed.protocol !== 'https:') {
    throw new Error('API 地址仅支持 http:// 或 https://');
  }
  if (parsed.username || parsed.password) throw new Error('API 地址不能包含用户名或密码');
  const host = parsed.hostname.toLowerCase().replace(/^\[|\]$/g, '').replace(/\.$/, '');
  if (host === 'metadata.google.internal') throw new Error('不允许访问内部元数据地址');
  if (process.env.MUSICDL_AI_ALLOW_PRIVATE !== '1') {
    const addresses = net.isIP(host)
      ? [{ address: host }]
      : await dns.lookup(host, { all: true, verbatim: true });
    if (!addresses.length || addresses.some((item) => isPrivateAddress(item.address))) {
      throw new Error('API 地址指向内网或保留地址');
    }
  }
  return parsed.toString();
}

async function chatCompletion(cfg, messages, timeoutSec) {
  const base = String(cfg.base_url || '').replace(/\/+$/, '');
  const url = await validateEndpointUrl(base.endsWith('/chat/completions') ? base : `${base}/chat/completions`);
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), (timeoutSec || cfg.timeout || 90) * 1000);
  try {
    const resp = await fetch(url, {
      method: 'POST',
      redirect: 'manual',
      headers: {
        'Content-Type': 'application/json',
        Authorization: `Bearer ${cfg.api_key || ''}`,
        'User-Agent': 'MusicDL-Web/2.1',
      },
      body: JSON.stringify({
        model: cfg.model || 'deepseek-flash',
        messages,
        temperature: 0.3,
        stream: false,
      }),
      signal: controller.signal,
    });
    const text = await resp.text();
    if (!resp.ok) {
      throw new Error(`HTTP ${resp.status}: ${text.slice(0, 300) || resp.statusText}`);
    }
    const obj = JSON.parse(text);
    return obj?.choices?.[0]?.message?.content || '';
  } finally {
    clearTimeout(timer);
  }
}

export async function testConfig(cfg) {
  if (!cfg.base_url || !cfg.api_key) {
    return [false, '请先填写 API 地址和 API Key'];
  }
  try {
    const out = await chatCompletion(cfg, [{ role: 'user', content: '回复两个字：可用' }], 30);
    return [true, String(out || '').trim().slice(0, 60) || '(空响应)'];
  } catch (err) {
    return [false, `${err.name || 'Error'}: ${err.message || err}`];
  }
}
