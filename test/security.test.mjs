import assert from 'node:assert/strict';
import test from 'node:test';

import { isPrivateAddress, validateEndpointUrl } from '../lib/translator.js';
import { REGISTERED_SOURCES } from '../lib/sources.js';
import { conflictsFor, fetchUpstreamSafe, normText } from '../server.js';

test('private and mapped addresses are rejected', () => {
  for (const ip of ['127.0.0.1', '10.0.0.1', '169.254.169.254', '::1', '::ffff:127.0.0.1', 'fc00::1', 'fe80::1']) {
    assert.equal(isPrivateAddress(ip), true, ip);
  }
  assert.equal(isPrivateAddress('8.8.8.8'), false);
});

test('validateEndpointUrl blocks metadata, loopback, credentials and unsupported protocols', async () => {
  await assert.rejects(validateEndpointUrl('http://127.0.0.1:8080/v1'), /内网|保留/);
  await assert.rejects(validateEndpointUrl('http://[::1]/v1'), /内网|保留/);
  await assert.rejects(validateEndpointUrl('http://169.254.169.254/latest'), /内网|保留/);
  await assert.rejects(validateEndpointUrl('http://metadata.google.internal/v1'), /元数据/);
  await assert.rejects(validateEndpointUrl('https://user:pass@8.8.8.8/v1'), /用户名或密码/);
  await assert.rejects(validateEndpointUrl('file:///etc/passwd'), /http/);
});

test('validateEndpointUrl allows a public literal endpoint', async () => {
  assert.equal(await validateEndpointUrl('https://8.8.8.8/v1/chat/completions'), 'https://8.8.8.8/v1/chat/completions');
});

test('source registry only advertises implemented sources', () => {
  assert.deepEqual(REGISTERED_SOURCES, [
    'AudiusMusicClient',
    'DeezerMusicClient',
    'ITunesMusicClient',
    'KugouMusicClient',
    'NeteaseMusicClient',
    'QQMusicClient',
  ]);
});

test('normText keeps underscores so filename title parsing works', () => {
  assert.equal(normText('告白气球_周杰伦'), '告白气球_周杰伦');
  assert.equal(normText('hello_world!'), 'hello_world');
  assert.equal(normText('周杰伦-晴天'), '周杰伦 晴天');
});

test('conflictsFor matches the filename title part split on underscore', () => {
  const song = { song_name: '告白气球', singers: '周杰伦', album: '' };
  const item = { stem: '告白气球_周杰伦', title: '告白气球 周杰伦', artist: '周杰伦', album: '', isrc: '' };
  assert.deepEqual(conflictsFor(song, item), ['文件名', '艺术家']);
});

test('fetchUpstreamSafe rejects loopback and private upstream URLs', async () => {
  await assert.rejects(fetchUpstreamSafe('http://127.0.0.1:8080/a.mp3'), /上游地址不安全/);
  await assert.rejects(fetchUpstreamSafe('http://169.254.169.254/latest/meta-data'), /上游地址不安全/);
  await assert.rejects(fetchUpstreamSafe('file:///etc/passwd'), /上游地址不安全/);
});
