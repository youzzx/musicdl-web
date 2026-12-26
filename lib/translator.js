import fs from 'node:fs';
import path from 'node:path';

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

const LRC_TIME = /^\s*((?:\[(?:ti|ar|al|by|offset|re|ve|length|lang|au|la|tool):[^\]]*\]|\[\d{1,3}:\d{1,2}(?:[.:]\d{1,3})?\])+)/i;
const LRC_META = /^\s*\[(?:ti|ar|al|by|offset|re|ve|length|lang|au|la|tool):/i;
const HAN = /[\u3400-\u4dbf\u4e00-\u9fff\u3000-\u303f\uff00-\uffef]/;
const FOREIGN_SCRIPT = /[\u3040-\u30ff\u31f0-\u31ff\uac00-\ud7af\u1100-\u11ff\u3130-\u318f\u0400-\u052f\u0370-\u03ff\u1f00-\u1fff\u0600-\u06ff\u0750-\u077f\u08a0-\u08ff\u0590-\u05ff\u0900-\u097f\u0e00-\u0e7f\uff66-\uff9f]/;
const LETTER = /\p{L}/u;
const CJK = /[\u3400-\u4dbf\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af\u3000-\u303f\uff00-\uffef]/;
const CHINESE_TARGETS = ['中文', '简体', '繁體', '繁体', '粤语', '粤語'];
const CJK_TARGETS = ['中文', '简体', '繁體', '繁体', '日本', '한국', '朝鲜', '粤语', '粤語'];

function isChineseTarget(target) {
  const t = String(target || '');
  return CHINESE_TARGETS.some((k) => t.includes(k));
}

function isCjkTarget(target) {
  const t = String(target || '');
  return CJK_TARGETS.some((k) => t.includes(k));
}

export function needsTranslation(text, target) {
  const s = String(text || '').trim();
  if (!s) return false;
  if (LRC_META.test(s)) return false;
  if ((s.startsWith('[') && s.endsWith(']')) || (s.startsWith('（') && s.endsWith('）')) || (s.startsWith('(') && s.endsWith(')'))) {
    return false;
  }
  if (isChineseTarget(target)) {
    if (FOREIGN_SCRIPT.test(s)) return true;
    if (HAN.test(s)) return false;
    return LETTER.test(s);
  }
  if (isCjkTarget(target)) {
    return !CJK.test(s);
  }
  return LETTER.test(s);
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
  fs.writeFileSync(path.join(cacheDir, CONFIG_FILE_NAME), JSON.stringify(cfg, null, 2), 'utf8');
  return cfg;
}

export function isReady(cfg) {
  return Boolean(cfg && cfg.enabled && cfg.api_key && cfg.base_url);
}

function validateEndpointUrl(rawUrl) {
  const parsed = new URL(rawUrl);
  if (parsed.protocol !== 'http:' && parsed.protocol !== 'https:') {
    throw new Error('API 地址仅支持 http:// 或 https://');
  }
  const host = parsed.hostname.toLowerCase();
  if (host === '169.254.169.254' || host === 'metadata.google.internal') {
    throw new Error('不允许访问内部元数据地址');
  }
  return parsed.toString();
}

async function chatCompletion(cfg, messages, timeoutSec) {
  const base = String(cfg.base_url || '').replace(/\/+$/, '');
  const url = validateEndpointUrl(base.endsWith('/chat/completions') ? base : `${base}/chat/completions`);
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), (timeoutSec || cfg.timeout || 90) * 1000);
  try {
    const resp = await fetch(url, {
      method: 'POST',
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

export function splitLyrics(lyrics) {
  return String(lyrics || '').split(/\r?\n/).map((line) => {
    if (LRC_META.test(line)) return ['', line.trim()];
    const m = line.match(LRC_TIME);
    if (m) return [m[0].trim(), line.slice(m[0].length).trim()];
    return ['', line.trim()];
  });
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

export async function translateLyrics(lyrics, cfg) {
  if (!isReady(cfg)) return [null, 'AI 翻译未启用或未配置 api_key'];
  const rows = splitLyrics(lyrics);
  if (!rows.length) return [null, '歌词为空'];
  const target = cfg.target_lang || '中文';
  const todo = [];
  rows.forEach(([, text], idx) => {
    if (needsTranslation(text, target)) todo.push(idx);
  });
  if (!todo.length) return [null, '没有需要翻译的行（整首都是中文或纯符号）'];

  const translated = new Array(rows.length).fill('');
  try {
    for (let i = 0; i < todo.length; i += 60) {
      const sliceIdx = todo.slice(i, i + 60);
      const numbered = sliceIdx.map((rowIdx, k) => `${k + 1}. ${rows[rowIdx][1]}`);
      const prompt = [
        `把下面的歌词逐行翻译成${target}。`,
        '要求：',
        '1. 每行以原有编号开头，编号必须与输入一一对应，不要合并或拆分行；',
        '2. 只是翻译，不要保留原文；不要在中途解释或加注；',
        '3. 只输出译文，不要任何解释、不要加引号或额外标点；',
        '4. 空行返回空内容。',
        '',
        ...numbered,
      ].join('\n');
      const out = await chatCompletion(cfg, [
        { role: 'system', content: `你是专业的音乐歌词翻译，把歌词准确、自然地译成${target}。` },
        { role: 'user', content: prompt },
      ]);
      const got = new Map();
      for (const line of String(out || '').split(/\r?\n/)) {
        const m = line.match(/^\s*(\d+)\s*[.、)]\s*(.*)$/);
        if (m) got.set(Number(m[1]), m[2].trim());
      }
      sliceIdx.forEach((rowIdx, k) => {
        translated[rowIdx] = got.get(k + 1) || '';
      });
    }
    const lines = rows.map(([ts, orig], i) => {
      const text = translated[i] || orig;
      return ts ? `${ts}${text}` : text;
    });
    return [lines.join('\n'), null];
  } catch (err) {
    return [null, `${err.name || 'Error'}: ${err.message || err}`];
  }
}

export function makeBilingual(original, translated) {
  const oRows = splitLyrics(original);
  const tRows = splitLyrics(translated);
  const n = Math.max(oRows.length, tRows.length);
  const lines = [];
  for (let i = 0; i < n; i += 1) {
    const o = oRows[i] || ['', ''];
    const t = tRows[i] || ['', ''];
    const ts = o[0] || t[0];
    if (o[1]) lines.push(ts ? `${ts}${o[1]}` : o[1]);
    const tr = t[1].trim();
    if (tr && tr !== o[1].trim()) {
      lines.push(ts ? `${ts}「${tr}」` : `「${tr}」`);
    }
  }
  return lines.join('\n');
}
