#!/usr/bin/env node
/**
 * test_issue_dashboard.js — 独立回归：添加账号 UI + 导入契约 + 模型上下文契约。
 *
 * 不启动网关、不访问网络、不读取真实账号；只读 dashboard.html。
 * 运行：node test_issue_dashboard.js
 */
'use strict';

const fs = require('fs');
const path = require('path');
const assert = require('assert');
const { test } = require('node:test');

const htmlPath = path.join(__dirname, 'dashboard.html');
const html = fs.readFileSync(htmlPath, 'utf8');
let passed = 0;
const failures = [];

function check(name, fn) {
  try {
    fn();
    passed += 1;
  } catch (err) {
    failures.push({ name, message: err && err.message || String(err) });
  }
}

function extract(startMarker, endMarker) {
  const start = html.indexOf(startMarker);
  const end = html.indexOf(endMarker, start + startMarker.length);
  if (start < 0 || end < 0) {
    throw new Error('missing marker: ' + startMarker + ' / ' + endMarker);
  }
  return html.slice(start, end);
}

function loadContracts() {
  const importSrc = extract('/* BEGIN-IMPORT-CONTRACT', '/* END-IMPORT-CONTRACT */');
  const contextSrc = extract('/* BEGIN-CONTEXT-CONTRACT', '/* END-CONTEXT-CONTRACT */');
  const checkinSrc = extract('/* BEGIN-CHECKIN-CONTRACT', '/* END-CHECKIN-CONTRACT */');
  const esc = s => String(s ?? '');
  return new Function(
    'esc',
    importSrc + '\n' + contextSrc + '\n' + checkinSrc + '\n' +
    'return { normalizeImportPreview, summarizeImportResult, formatApiError, ' +
    'contextKeyOf, contextLabelEquals, resolveContextSelection, contextBudgetNote, ' +
    'checkinState, checkinBadge, localDayString };'
  )(esc);
}

test('用量洞察显示签到百分比并选出最快耗尽账号', async () => {
  const elements = new Map(['insightCards', 'insDays', 'insAct', 'insActBar']
    .map(id => [id, { style: {} }]));
  const response = new Map();
  const source = extract('function _usd(v)', 'function _stagger(i)')
    + extract('function _formatDaysLeft(days)', 'function renderRemaining()');
  const loadInsights = new Function('document', 'getJSON', 'requestAnimationFrame', `
    const INSIGHT_ICONS = {};
    let INSIGHT_GRANTS, INSIGHT_REMAIN, INSIGHT_ACTIVITY, INSIGHT_SIG;
    let INSIGHT_ANIMATE = false;
    const fmt = value => String(value || 0);
    const esc = String;
    const renderCreditsComposition = () => {};
    const renderGrants = () => {};
    const renderRemaining = () => {};
    const renderActivity = () => {};
    ${source}
    return loadInsights;
  `)({ getElementById: id => elements.get(id) }, async url => response.get(url), fn => fn());

  response.set('/accounts/activity?limit=100', { summary: { ok: 5, failed: 0 } });
  response.set('/usage/remaining', { rows: [
    { account: '无样本', days_left: null },
    { account: '账号甲', days_left: 4 },
    { account: '账号乙', days_left: 1.25 },
  ] });
  await loadInsights(false);
  assert.strictEqual(elements.get('insAct').textContent, '100%');
  assert.strictEqual(elements.get('insActBar').style.width, '100%');
  assert.strictEqual(elements.get('insDays').textContent, '1.3 天');
  assert.ok(elements.get('insightCards').innerHTML.includes('账号乙'));

  response.set('/accounts/activity?limit=100', { summary: { ok: 2, failed: 1 } });
  await loadInsights(false);
  assert.strictEqual(elements.get('insAct').textContent, '66.7%');
  response.set('/accounts/activity?limit=100', { summary: { ok: 0, failed: 1 } });
  await loadInsights(false);
  assert.strictEqual(elements.get('insAct').textContent, '0%');
  response.delete('/accounts/activity?limit=100');
  response.delete('/usage/remaining');
  await loadInsights(false);
  assert.strictEqual(elements.get('insAct').textContent, '—');
  assert.strictEqual(elements.get('insDays').textContent, '—');
});

test('等价花费卡片：金额、未定价清单与旧网关兜底', async () => {
  const elements = new Map(['insightCards', 'insCost', 'insCostBar'].map(id => [id, { style: {} }]));
  const response = new Map();
  const source = extract('function _usd(v)', 'function _stagger(i)')
    + extract('function _formatDaysLeft(days)', 'function renderRemaining()');
  const loadInsights = new Function('document', 'getJSON', 'requestAnimationFrame', `
    const INSIGHT_ICONS = {};
    let INSIGHT_GRANTS, INSIGHT_REMAIN, INSIGHT_ACTIVITY, INSIGHT_SIG;
    let INSIGHT_ANIMATE = false;
    const fmt = value => String(value || 0);
    const esc = String;
    const renderCreditsComposition = () => {};
    const renderGrants = () => {};
    const renderRemaining = () => {};
    const renderActivity = () => {};
    ${source}
    return loadInsights;
  `)({ getElementById: id => elements.get(id) }, async url => response.get(url), fn => fn());

  response.set('/usage', { cost_usd: 42.7076 });
  response.set('/pricing', { table: { 'glm-5.3': {}, 'GLM-5.3-FlashX': {} },
    unpriced: ['auto', 'Doubao-Seed-2.1-Pro'] });
  await loadInsights(false);
  assert.strictEqual(elements.get('insCost').textContent, '$42.71');
  let html = elements.get('insightCards').innerHTML;
  assert.ok(html.includes('2 个模型未定价'), html);
  // 未定价的模型名进 tooltip 第二行：要补 pricing-overrides.json 得先知道是谁。
  assert.ok(html.includes('未定价：auto、Doubao-Seed-2.1-Pro'), html);
  assert.ok(!html.includes('全部模型已定价'), html);
  assert.strictEqual(elements.get('insCostBar').style.width, '50%');   // 4 个用过，2 个有价

  response.set('/pricing', { table: { 'glm-5.3': {} }, unpriced: [] });
  await loadInsights(false);
  assert.ok(elements.get('insightCards').innerHTML.includes('全部模型已定价'));

  // 旧网关 / 请求失败：响应里没有 unpriced，不能说成「0 个未定价」。
  response.set('/pricing', { prices: {}, overrides: {} });
  await loadInsights(false);
  html = elements.get('insightCards').innerHTML;
  assert.ok(html.includes('参考价表暂不可用'), html);
  assert.ok(!html.includes('全部模型已定价'), html);
});

let contracts = null;
check('抽取导入/上下文契约纯函数', () => {
  contracts = loadContracts();
  assert.strictEqual(typeof contracts.normalizeImportPreview, 'function');
  assert.strictEqual(typeof contracts.summarizeImportResult, 'function');
  assert.strictEqual(typeof contracts.formatApiError, 'function');
  assert.strictEqual(typeof contracts.resolveContextSelection, 'function');
  assert.strictEqual(typeof contracts.checkinState, 'function');
});

check('签到徽标：后端只返回 credits.checked_in 也显示已签到（issue #16）', () => {
  const today = contracts.localDayString();
  const row = {credits: {checked_in: true, checkin_at: today}};
  const state = contracts.checkinState(row, today);
  assert.strictEqual(state.done, true);
  assert.strictEqual(state.date, today);
  assert.ok(contracts.checkinBadge(row).includes('今日已签到'));
});

check('签到徽标：跨天旧缓存不显示今日已签到', () => {
  const row = {credits: {checked_in: true, checkin_at: '2000-01-01 23:59:59'}};
  assert.strictEqual(contracts.checkinState(row, '2026-12-04').done, false);
  assert.ok(contracts.checkinBadge(row).includes('今日未签到'));
  assert.strictEqual(
    contracts.checkinState({credits: {checked_in: true}}, '2026-12-04').done,
    false,
    '没有日期时不能猜成今天'
  );
});

check('签到徽标：新后端 checkedInToday 优先于 credits 缓存', () => {
  const row = {
    checkedInToday: false,
    lastCheckinDate: '2026-12-04',
    credits: {checked_in: true, checkin_at: '2026-12-04 11:24:03'}
  };
  assert.strictEqual(contracts.checkinState(row, '2026-12-04').done, false);
  assert.strictEqual(
    contracts.checkinState({checkedInToday: true, lastCheckinDate: '2026-12-04'}, '2026-12-04').done,
    true
  );
});

check('签到徽标：旧后端时区、epoch、无效时间与当日未来值', () => {
  const now = new Date(2026, 11, 5, 0, 15);
  const earlier = new Date(2026, 11, 5, 0, 10);
  const today = contracts.localDayString(now);
  function done(at, checked = true){
    return contracts.checkinState({credits: {checked_in: checked, checkin_at: at}}, today, now).done;
  }
  assert.strictEqual(done(earlier.toISOString()), true);
  assert.strictEqual(done(earlier.getTime()), true);
  assert.strictEqual(done(String(earlier.getTime() / 1000)), true);
  assert.strictEqual(done(today + ' 00:16:00'), false);
  assert.strictEqual(done(today + 'junk'), false);
  assert.strictEqual(done(today + ' 27:00:00'), false);
  assert.strictEqual(done(today + ' 00:10:00', 'false'), false);
  assert.strictEqual(done('2026-12-04 23:59:59'), false);
});

check('所有内联脚本语法可编译', () => {
  const blocks = [...html.matchAll(/<script(?:\s[^>]*)?>([\s\S]*?)<\/script>/g)]
    .map(m => m[1])
    .filter(src => src.trim());
  assert.ok(blocks.length >= 2, 'expected inline scripts');
  blocks.forEach((src, index) => {
    try {
      new Function(src);
    } catch (err) {
      throw new Error('script block #' + index + ' syntax error: ' + err.message);
    }
  });
});

check('新 preview 契约：accounts[action] + errors', () => {
  const view = contracts.normalizeImportPreview({
    accounts: [
      { uid: 'a', action: 'add' },
      { uid: 'b', action: 'update' },
      { uid: 'c', action: 'skip', reason: 'exists' },
      { uid: 'd', action: 'add' }
    ],
    errors: ['row 4 invalid']
  });
  assert.deepStrictEqual(view.counts, { add: 2, update: 1, skip: 1, invalid: 0, errors: 1 });
  assert.strictEqual(view.added.length, 2);
  assert.strictEqual(view.updated.length, 1);
  assert.strictEqual(view.skipped.length, 1);
  assert.strictEqual(view.errors.length, 1);
});

check('旧 preview 契约：added/updated/skipped/invalid 数组', () => {
  const view = contracts.normalizeImportPreview({
    added: [{ uid: 'a' }],
    updated: [{ uid: 'b' }],
    skipped: [{ uid: 'c' }],
    invalid: [{ uid: 'd', reason: 'bad token' }]
  });
  assert.deepStrictEqual(view.counts, { add: 1, update: 1, skip: 1, invalid: 1, errors: 0 });
});

check('新 import 结果：imported/updated/skipped 整数 + errors', () => {
  const summary = contracts.summarizeImportResult({
    imported: 3,
    updated: 2,
    skipped: 1,
    errors: ['uid x: refreshToken expired']
  }, 6);
  assert.strictEqual(summary.imported, 3);
  assert.strictEqual(summary.updated, 2);
  assert.strictEqual(summary.skipped, 1);
  assert.strictEqual(summary.touched, 5);
  assert.strictEqual(summary.errors.length, 1);
});

check('旧 import 结果：added/updated/skipped 数组仍兼容', () => {
  const summary = contracts.summarizeImportResult({
    added: [1, 2, 3],
    updated: [4],
    skipped: [5],
    invalid: [{ reason: 'bad' }]
  }, 5);
  assert.strictEqual(summary.imported, 3);
  assert.strictEqual(summary.updated, 1);
  assert.strictEqual(summary.skipped, 1);
  assert.strictEqual(summary.errors.length, 1);
});

check('login 501 JSON 转可读错误（status/message/error.message）', () => {
  const msg = contracts.formatApiError({
    status: 501,
    message: 'device login is not supported',
    error: { message: 'unsupported in this build', type: 'invalid_request_error' }
  });
  assert.ok(msg.includes('[501]'), msg);
  assert.ok(msg.includes('device login is not supported'), msg);
  assert.ok(msg.includes('invalid_request_error'), msg);
  const nested = contracts.formatApiError({ error: { message: 'only nested message' } });
  assert.strictEqual(nested, 'only nested message');
  const asError = contracts.formatApiError(new Error('network down'), 'fallback');
  assert.strictEqual(asError, 'network down');
});

check('context_window_selected 优先于本地缓存', () => {
  const selected = contracts.resolveContextSelection(
    { id: 'm1', upstream_key: 'k1', context_window_selected: '256K' },
    { k1: '128K' }
  );
  assert.strictEqual(selected, '256K');
  assert.strictEqual(contracts.contextKeyOf({ id: 'm1', upstream_key: 'k1' }), 'k1');
});

check('上下文缓存回退支持 upstream key / model id，数值标签可等价比较', () => {
  assert.strictEqual(
    contracts.resolveContextSelection({ id: 'm1', upstream_key: 'k1' }, { k1: '128K' }),
    '128K'
  );
  assert.strictEqual(
    contracts.resolveContextSelection({ id: 'm1', upstream_key: 'k1' }, { m1: 128000 }),
    '128000'
  );
  assert.strictEqual(contracts.resolveContextSelection({ id: 'm1' }, {}), '');
  assert.ok(contracts.contextLabelEquals('128K', '128K'));
  assert.ok(contracts.contextLabelEquals(128000, '128000'));
  assert.ok(!contracts.contextLabelEquals('128K', '256K'));
  assert.ok(!contracts.contextLabelEquals('', ''));
});

check('预算说明明确是本机保守估算、不截断历史', () => {
  const note = contracts.contextBudgetNote();
  assert.ok(note.includes('UTF-8'), note);
  assert.ok(note.includes('保守'), note);
  assert.ok(note.includes('不截断历史'), note);
  assert.ok(note.includes('不等于'), note);
});

const mustContain = [
  'openAddAccount',
  'openRefreshTokenImport',
  'doImportRefreshToken',
  'beginAddByScan',
  'parseImportPaste',
  'importAllDesktop',
  'refresh_token: token',
  'context_window_selected',
  'window.MODEL_REALM = realm',
  'realm: realm',
  'resolveContextSelection',
  'contextBudgetNote',
  'ctxEq(ctxCur, l)',
  'id="btnCheckin"',
  'id="sectionGrowthTasks"',
  'adminGroupAction(\'checkin\',this)',
  'async function doCheckin(btn)',
  'function checkinBadge(a)',
  'async function runGrowthTasks(btn)',
  'async function triggerCatTravel(btn)',
  'normalizeImportPreview',
  'summarizeImportResult',
  'desktopImportSummary',
  "d.valid",
  "data-path",
  "data-realm",
  '浏览器 OAuth 登录',
  'async function oauthStart('
];
mustContain.forEach(token => {
  check('dashboard 必须包含: ' + token, () => {
    assert.ok(html.includes(token), 'missing token: ' + token);
  });
});

const mustNotContain = [
  '添加账号 (OAuth)',
  'OAuth 设备授权',
  'Personal Access Token',
  '导入 PAT',
  'id="patModal"',
  'openPatImport',
  'doImportPat',
  'probeLoginUnsupported(this)',
  '设备授权登录（当前构建不支持）',

];
mustNotContain.forEach(token => {
  check('dashboard 不得包含: ' + token, () => {
    assert.ok(!html.includes(token), 'unexpected token: ' + token);
  });
});

check('浏览器 OAuth 提供开始、轮询、取消与回调并避免 setInterval 重叠', () => {
  ["oauthRequest('start'", "oauthRequest('poll?state='", "oauthRequest('cancel'", "oauthRequest('callback'"].forEach(token => {
    assert.ok(html.includes(token), 'missing OAuth endpoint: ' + token);
  });
  assert.ok(html.includes('AbortController'), 'polling must be abortable');
  assert.ok(!/setInterval\s*\(\s*poll/i.test(html), 'login polling must not overlap');
});

check('模型上下文保存请求携带目录区域', () => {
  const start = html.indexOf('async function saveModelContext');
  const end = html.indexOf('\n}', start);
  const body = html.slice(start, end);
  assert.ok(body.includes('/settings/model-context'), 'missing endpoint');
  assert.ok(body.includes('realm: realm'), 'missing realm in payload');
  assert.ok(body.includes('window.MODEL_REALM'), 'missing MODEL_REALM source');
  assert.ok(body.includes('context_window_selected'), 'missing selected write-back');
});

check('导入预览/提交使用统一契约函数', () => {
  assert.ok(html.includes('normalizeImportPreview(res)'), 'preview must normalize');
  assert.ok(html.includes('summarizeImportResult(r.result || r'), 'commit must summarize');
});

check('关键模态框 id 唯一', () => {
  ['loginModal', 'refreshTokenModal', 'importModal', 'desktopScanModal'].forEach(id => {
    const count = (html.match(new RegExp('id="' + id + '"', 'g')) || []).length;
    assert.strictEqual(count, 1, id + ' should appear exactly once, got ' + count);
  });
});

check('临期派发：限额字段、offNote 与可见徽标', () => {
  const fields = extract('var LIMIT_FIELDS = [', '];');
  assert.match(fields, /key: 'expiring_max_share'/);
  assert.match(fields, /offNote: '0 = 不设上限（优先派发给临期账号）'/);

  const noteSrc = extract('function limitNote(', '\n}\n');
  const limitNote = new Function(noteSrc + '\n}\nreturn limitNote;')();
  assert.strictEqual(limitNote('global', '%', 0, 0, '0 = 不设上限'), '0 = 不设上限');
  assert.strictEqual(limitNote('global', '%', 50, 50, '0 = 不设上限'), '全局阈值 50 %');
  assert.strictEqual(limitNote('cn', '%', 0, null, '0 = 不设上限'), '继承全局（0 = 不设上限）');
  assert.strictEqual(limitNote('cn', '%', 50, 0, '0 = 不设上限'), '0 = 不设上限');
  assert.strictEqual(limitNote('global', '积分点数', 0, 0), '0 = 关闭这条护栏');
  assert.strictEqual(limitNote('cn', '积分点数', 50, 0), '关闭（本区域不启用）');
  assert.strictEqual(limitNote('cn', '积分点数', 0, null), '继承全局（global 为 0 → 本区域关闭）');

  const badgeSrc = extract('function accountGuardBadge(a){', '\n}\n');
  const badge = new Function('esc', 'fmt', badgeSrc + '\n}\nreturn accountGuardBadge;')(
    s => String(s ?? ''), n => n ?? 0);
  const proportional = badge({ expiringWindowDays: 7, inExpiringWindow: true,
    drainMode: 'proportional', drainShare: 37.5 });
  assert.match(proportional, />临期派发</);
  assert.match(proportional, /派发份额 37\.5%/);
  assert.doesNotMatch(proportional, /优先派发/);
  const legacy = badge({ expiringWindowDays: 7, inExpiringWindow: true, drainMode: 'legacy', drainShare: 0 });
  assert.match(legacy, />临期派发</);
  assert.match(legacy, /优先派发/);
  assert.doesNotMatch(legacy, /派发份额/);
  assert.match(badge({ expiringWindowDays: 7, inExpiringWindow: false, drainMode: 'proportional' }), />未启用</);
  assert.match(badge({}), />未启用</);
  const blocked = badge({ expiringWindowDays: 7, inExpiringWindow: true, drainMode: 'proportional',
    reserveCredits: 100, reserveBlocked: true, credits: { remain: 5 } });
  assert.match(blocked, />已暂停</);
  assert.match(blocked, /派发份额/);
});

check('模型冷却徽标：剩余时长 + 北京时间恢复点（东 8 区）', () => {
  const helpers = extract('function fmtCstTime(epochSec){', 'var pct = v =>');
  const { fmtCstTime, fmtRemain, modelCooldownBadges } = new Function(
    'esc',
    helpers.replace('var pct = v =>', 'return; var pct = v =>')
      + '\nreturn { fmtCstTime, fmtRemain, modelCooldownBadges };'
  )(s => String(s ?? ''));
  // 东 8 区固定时刻：2026-12-05 00:00:00 CST = epoch 1796400000
  assert.strictEqual(fmtCstTime(1796400000), '2026-12-05 00:00:00');
  assert.strictEqual(fmtCstTime(0), '');
  // 剩余口径：2h 内 mm:ss，1h+ 用「x 小时 y 分」，跨天带「x 天」
  assert.strictEqual(fmtRemain(7200 - 1), '1 小时 59 分');
  assert.strictEqual(fmtRemain(86400 * 2 + 7261), '2 天 2 小时 1 分');
  assert.strictEqual(fmtRemain(90), '1:30');
  assert.strictEqual(fmtRemain(0), '0:00');
  // 徽标：显示名 + 剩余 + 业务码；悬停给恢复时间（北京时间）与档位
  const badges = modelCooldownBadges({ modelCooldowns: [
    { model: 'Seed-2.1-Turbo', upstreamKey: 'dola-seed-2.0-code', remaining: 7200 - 1,
      until: 1796400000, reason: 'limit', code: 3004, strikes: 1 },
    { model: 'GLM-5.3', upstreamKey: 'glm-5.3', remaining: 90,
      until: 1796400100, reason: 'quota', code: 4008 },
  ]});
  assert.match(badges, /Seed-2\.1-Turbo 冷却 1 小时 59 分 \(3004\)/);
  assert.match(badges, /GLM-5\.3 冷却 1:30/);
  assert.match(badges, /2026-12-05 00:00:00/);
  assert.match(badges, /第1档/);
  // 没有冷却的账号不出任何标记；后端未提供字段时同样安全
  assert.strictEqual(modelCooldownBadges({ modelCooldowns: [] }), '');
  assert.strictEqual(modelCooldownBadges({}), '');
});

test('编辑分组和单账号刷新使用同尾号账号各自的操作标识', async () => {
  // accountRow 的用量三列走同一段联接/渲染辅助函数（usageCell 等），一起切出来
  const usageSource = extract('/* ---- 账号用量三列', 'function accountRow(a){');
  const rowSource = extract('function accountRow(a){', '// issue #69：账号备注');
  const row = new Function('esc', 'USAGE_BY_ACCOUNT', 'USAGE_TODAY_BY_ACCOUNT', 'teamBadge', 'checkinBadge',
    'accountGuardBadge', 'creditsDeltaChip', 'fmt', 'modelCooldownBadges',
    usageSource + '\n' + rowSource + '\nreturn accountRow;'
  )(s => String(s ?? ''), { byHash: {}, byTail: {} }, null, () => '', () => '', () => '', () => '', n => n ?? 0,
    () => '');
  const first = { uid: '…8560', uidHash: '0123456789abcdef', group: '', enabled: true };
  const second = { ...first, uidHash: 'fedcba9876543210', group: '原分组' };
  const markup = row(second);
  assert.match(markup, /data-uid="fedcba9876543210" onclick="adminEditGroup\(this\.dataset\.uid\)">编辑组/);
  assert.match(markup, /data-uid="fedcba9876543210" onclick="refreshOne\(this\.dataset\.uid, this\)">刷新凭证/);
  assert.match(html, /adminGroupAction\('refresh',this\)">刷新组凭证/);

  const requests = [];
  const messages = [];
  const dialog = {
    dataset: {}, open: false,
    showModal() { this.open = true; },
    close() { this.open = false; }
  };
  const fields = { disabled: false };
  const input = { value: '' };
  const error = {};
  const elements = {
    accountGroupDialog: dialog, accountGroupName: input, accountGroupTarget: {}, accountGroupError: error
  };
  const responses = [
    new Error('invalid account group'), { ok: true }, { ok: true },
    { results: [{ ok: { skipped: true, reason: 'token 未进入刷新窗口' } }] }
  ];
  const { adminEditGroup, adminSaveGroup, refreshOne } = new Function(
    'window', 'document', 'postJSON', 'loadAccounts', 'toast',
    extract('function adminEditGroup(uid){', 'async function adminGroupAction(') +
    extract('async function refreshOne(uid, btn){', 'async function testAccount(') +
    '\nreturn { adminEditGroup, adminSaveGroup, refreshOne };'
  )({ ACCOUNTS: [first, second] }, { getElementById: id => elements[id] },
    async (url, body) => {
      requests.push([url, body]);
      const response = responses.shift();
      if (response instanceof Error) throw response;
      return response;
    },
    async () => {}, (text, kind) => messages.push([text, kind]));

  adminEditGroup(second.uidHash);
  assert.equal(dialog.open, true);
  assert.equal(input.value, '原分组');
  input.value = ' 新分组 ';
  const event = { preventDefault() {}, currentTarget: { querySelector: () => fields } };
  await adminSaveGroup(event);
  assert.equal(dialog.open, true);
  assert.match(error.textContent, /invalid account group/);
  assert.equal(fields.disabled, false);
  await adminSaveGroup(event);
  assert.equal(dialog.open, false);
  assert.equal(error.textContent, '');

  adminEditGroup(second.uidHash);
  input.value = ' ';
  await adminSaveGroup(event);
  await refreshOne(second.uidHash, {});
  await refreshOne('', {});
  assert.deepEqual(requests, [
    ['/admin/accounts/group', { uids: [second.uidHash], group: '新分组' }],
    ['/admin/accounts/group', { uids: [second.uidHash], group: '新分组' }],
    ['/admin/accounts/group', { uids: [second.uidHash], group: '' }],
    ['/accounts/refresh', { uid: second.uidHash }]
  ]);
  assert.ok(messages.some(([message, kind]) => message === 'token 未进入刷新窗口' && kind === 'warn'));
});

test('账号表用量三列：按 uidHash 联接，主数字为今日、副行为累计', () => {
  const usageSource = extract('/* ---- 账号用量三列', 'function accountRow(a){');
  const sortSource = extract('function acctSortValue(a, key){', 'function sortAccountList(list){');
  const build = (all, today) => new Function(
    'esc', 'fmt', 'USAGE_BY_ACCOUNT', 'USAGE_TODAY_BY_ACCOUNT',
    usageSource + '\n' + sortSource +
      '\nreturn { indexUsageByAccount, usageFor, usageCell, localMidnightEpoch, fmtUsageCompact, acctSortValue };'
  )(s => String(s ?? ''), n => (n ?? 0).toLocaleString('en-US'), all, today);

  // /accounts 给的是脱敏 uid（…0001）+ uidHash；/usage/by-account 给完整 uid + uidHash
  const account = { uid: '…0001', uidTail: '0001', uidHash: 'eb1c9c64d64dc64d' };
  const all = build({ byHash: {}, byTail: {} }, null).indexUsageByAccount([
    { account: '1000000000000001', uidHash: 'eb1c9c64d64dc64d', requests: 90, total_tokens: 11445663, cached_tokens: 0 },
    { account: '2000000000000002', uidHash: 'f091044a044a044a', requests: 475, total_tokens: 24455653, cached_tokens: 4096 },
    { account: '(unattributed)', requests: 561, total_tokens: 0, cached_tokens: 0 }
  ]);
  const fresh = build(all, null);
  assert.strictEqual(fresh.usageFor(account, all).requests, 90);
  // 同尾号的另一行不能靠 uidTail 抢先命中：有 uidHash 时只认 uidHash
  assert.strictEqual(fresh.usageFor({ uid: '…0002', uidTail: '0002', uidHash: 'ffffffffffffffff' }, all).requests, undefined);
  assert.strictEqual(fresh.usageFor({}, all).requests, undefined);
  // 行里没有 uidHash（旧后端）才退回尾号匹配
  const legacy = fresh.indexUsageByAccount([{ account: '300000000000003', requests: 706 }]);
  assert.strictEqual(fresh.usageFor({ uid: '…0003', uidTail: '0003' }, legacy).requests, 706);

  const today = build(all, fresh.indexUsageByAccount([
    { account: '1000000000000001', uidHash: 'eb1c9c64d64dc64d', requests: 1, total_tokens: 2693, cached_tokens: 0 },
    { account: '2000000000000002', uidHash: 'f091044a044a044a', requests: 2, total_tokens: 33030, cached_tokens: 1024 }
  ]));
  const served = today.usageCell(account, 'requests', '请求');
  assert.match(served, /title="请求：今日 1，累计 90\n/);
  assert.match(served, /<div class="acct-usage-main">1<\/div>/);
  assert.match(served, /<div class="acct-usage-sub">累计 90<\/div>/);
  // 今日没有流量：主数字是 0（弱化显示），不是空白也不是「—」
  const idle = { uid: '…0004', uidTail: '0004', uidHash: '3ff5f593f593f593' };
  const idleCell = today.usageCell(idle, 'total_tokens', 'token');
  assert.match(idleCell, /<div class="acct-usage-main is-zero">0<\/div>/);
  assert.match(idleCell, /<div class="acct-usage-sub">累计 0<\/div>/);
  // 今日窗口没取到（接口失败 / 旧后端）：显示「—」，不把「不知道」伪装成 0
  const unknown = fresh.usageCell(account, 'cached_tokens', '缓存');
  assert.match(unknown, /<div class="acct-usage-main">—<\/div>/);
  assert.doesNotMatch(unknown, /is-zero/);
  assert.match(unknown, /title="缓存：今日 —，累计 0\n/);

  // 累计副行的紧凑写法：3 位有效数字，进位后换单位
  assert.strictEqual(fresh.fmtUsageCompact(11445663), '11.4M');
  assert.strictEqual(fresh.fmtUsageCompact(144567), '145K');
  assert.strictEqual(fresh.fmtUsageCompact(13500), '13.5K');
  assert.strictEqual(fresh.fmtUsageCompact(9999), '9,999');
  assert.strictEqual(fresh.fmtUsageCompact(10000), '10K');
  assert.strictEqual(fresh.fmtUsageCompact(1350), '1,350');
  assert.strictEqual(fresh.fmtUsageCompact(999950000), '1B');
  assert.strictEqual(fresh.fmtUsageCompact(0), '0');

  // 「今天」= 浏览器本地 0 点（epoch 秒），与服务器时区无关
  const midnight = new Date(fresh.localMidnightEpoch() * 1000);
  assert.strictEqual(midnight.getHours(), 0);
  assert.strictEqual(midnight.getMinutes(), 0);
  assert.ok(Date.now() - midnight.getTime() < 86400 * 1000);

  // 表头排序口径与单元格一致：今日；今日窗口没有时退回累计
  assert.strictEqual(today.acctSortValue(account, 'requests'), 1);
  assert.strictEqual(today.acctSortValue(account, 'tokens'), 2693);
  assert.strictEqual(fresh.acctSortValue(account, 'requests'), 90);
  assert.strictEqual(fresh.acctSortValue(account, 'cached'), 0);

  assert.match(html, /sortTh\("requests", "今日请求"/);
  assert.match(html, /sortTh\("tokens", "今日 token"/);
  assert.match(html, /sortTh\("cached", "今日缓存"/);
  assert.match(html, /getJSON\('\/usage\/by-account\?range=custom&since=' \+ localMidnightEpoch\(\)\)/);
  // 回归护栏：脱敏 uid 不能再当作用量表的键（那正是三列恒为 0 的原因）
  assert.doesNotMatch(html, /USAGE_BY_ACCOUNT\[a\.uid\]/);
});

test('额度构成按北京时间汇总最近到期日的剩余积分', () => {
  const expiry = '2026-11-30';
  const ts = Date.parse(expiry + 'T00:00:00+08:00') / 1000;
  const previousDay = ts - 86400;
  const now = previousDay + 3600;
  const nodes = { creditCompWrap: {}, grantsWrap: {} };
  const grants = [
    { uid: 'a', realm: 'cn', name: '已到期', expires_at: previousDay, remain: 100 },
    { uid: 'a', realm: 'cn', name: '已用完', expires_at: now + 60, remain: 0 },
    { uid: 'a', realm: 'cn', name: '同日稍晚', expires_at: ts + 3600, remain: 0.29 },
    { uid: 'a', realm: 'cn', name: '签到奖励', expires_at: ts, size: 100, remain: 42, used: 58 },
    { uid: 'a', realm: 'cn', name: '次日到期', expires_at: ts + 86400, remain: 200 },
    { uid: 'b', realm: 'cn', name: '另一个账号', expires_at: ts + 7200, remain: 246.5 },
    { uid: 'c', realm: 'cn', name: '另一日到期', expires_at: ts + 86400, remain: 50 },
    { uid: 'a', realm: 'intl', name: '海外额度', expires_at: now + 120, remain: 30 },
  ];
  const { renderCreditsComposition, renderGrants } = new Function(
    'document', 'esc', 'fmt', 'INSIGHT_GRANTS', '_stagger', 'Date',
    extract('var CREDITS_COMP_SIG', 'async function probeCredits(') +
    extract('function renderGrants(){', 'function renderRemaining(){') +
    '\nreturn { renderCreditsComposition, renderGrants };'
  )({ getElementById: id => nodes[id] }, String, String, grants, () => '',
    class extends Date { static now() { return now * 1000; } });
  const credits = { accounts: [
    { uid: 'a', realm: 'cn', credits_remain: 242.29 },
    { uid: 'b', realm: 'cn', credits_remain: 246.5 },
    { uid: 'c', realm: 'cn', credits_remain: 50 },
    { uid: 'd', realm: 'cn', credits_remain: 0 },
  ] };
  renderCreditsComposition(credits, { rows: grants });
  assert.match(nodes.creditCompWrap.innerHTML, />将到期积分<\/th>/);
  assert.match(nodes.creditCompWrap.innerHTML, /最早到期.*2026-11-30.*288\.79.*积分将到期/);
  assert.match(nodes.creditCompWrap.innerHTML, /<tr><td[^>]*>a<\/td>(?:(?!<\/tr>).)*>2026-11-30<\/td>.*?>42\.29<\/b><\/td>/);
  assert.match(nodes.creditCompWrap.innerHTML, /<tr><td[^>]*>b<\/td>(?:(?!<\/tr>).)*>2026-11-30<\/td>.*?>246\.50<\/b><\/td>/);
  assert.match(nodes.creditCompWrap.innerHTML, /<tr><td[^>]*>c<\/td>(?:(?!<\/tr>).)*>2026-12-01<\/td>.*?>50\.00<\/b><\/td>/);
  assert.doesNotMatch(nodes.creditCompWrap.innerHTML, />2026-11-29<\/td>/);
  renderCreditsComposition(credits, null);
  assert.match(nodes.creditCompWrap.innerHTML, />未获取<\/td>/);
  assert.doesNotMatch(nodes.creditCompWrap.innerHTML, /288\.79/);
  renderGrants();
  assert.match(nodes.grantsWrap.innerHTML, /<th scope="col" class="credit-cell-center">到期日<\/th>/);
  assert.match(nodes.grantsWrap.innerHTML, /签到奖励<\/td>.*>42<\/td>.*>2026-11-30<\/td>/);
});

test('调度状态行：随机签到窗口 / 今日时刻 / 执行状态，旧后端按 checkin_times 回退', () => {
  const source = extract('function _schedCheckinText(s){', 'async function loadSchedulerStatus(){');
  const checkinText = new Function(source + '\nreturn _schedCheckinText;')();
  const base = { checkin_ts: 1762131000, checkin_window_start: '09:00', checkin_window_end: '22:00', checkin_time: '15:30:00' };
  assert.strictEqual(checkinText(base), '09:00~22:00 随机（北京时间）· 今日 15:30:00 待执行');
  assert.strictEqual(checkinText({ ...base, checkin_passed: true }), '09:00~22:00 随机（北京时间）· 今日 15:30:00 待补跑');
  assert.strictEqual(checkinText({ ...base, checkin_fired: true, checkin_ok: true }), '09:00~22:00 随机（北京时间）· 今日 15:30:00 已执行');
  assert.strictEqual(checkinText({ ...base, checkin_fired: true, checkin_ok: false }), '09:00~22:00 随机（北京时间）· 今日 15:30:00 已执行，有失败，巡检会重试');
  // 旧后端（Qoder）没有随机签到字段：沿用 checkin_times
  assert.strictEqual(checkinText({ checkin_times: '09:00,21:00' }), '09:00,21:00');
  assert.strictEqual(checkinText({}), '-');
  assert.strictEqual(checkinText(null), '-');
});

test('调度状态行拼出随机签到、保活窗口、时区与上次/下次巡检', async () => {
  const source = extract('function _schedCheckinText(s){', 'async function triggerSchedulerNow(btn){');
  const elements = new Map();
  const document = {
    getElementById: id => {
      if (!elements.has(id)) elements.set(id, {});
      return elements.get(id);
    },
  };
  const status = {
    enabled: true, hours: [9, 21], mode: '每日 09:00 / 21:00 维护巡检；签到每天 09:00~22:00 北京时间随机时刻',
    checkin_ts: 1762131000, checkin_window_start: '09:00', checkin_window_end: '22:00', checkin_time: '15:30:00',
    timezone: 'KST +0900', last_run_time: '2026-12-03 09:12:30', next_run_time: '2026-12-03 21:12:30',
  };
  const filled = [];
  const load = new Function('document', 'getJSON', 'window', '_schedFillEditor',
    source + '\nreturn loadSchedulerStatus;')(
      document, async () => status, { VIEW_REALM: 'cn' }, s => filled.push(s));
  await load();
  // 「排程设置」编辑器跟着同一次 status 回填
  assert.strictEqual(filled.length, 1);
  assert.strictEqual(filled[0], status);
  assert.strictEqual(elements.get('schedTimes').textContent,
    '签到 09:00~22:00 随机（北京时间）· 今日 15:30:00 待执行 · 保活 09:00/21:00'
    + ' · 时区 KST +0900 · 上次 2026-12-03 09:12:30 · 下次 2026-12-03 21:12:30');
  assert.strictEqual(elements.get('schedStatusText').textContent, '运行中 · ' + status.mode);
  assert.strictEqual(elements.get('btnToggleSched').textContent, '暂停调度');
  assert.strictEqual(elements.get('schedDot').className, 'dot');
  // 国际版视图：服务端 mode_intl 说明没有每日签到
  const loadIntl = new Function('document', 'getJSON', 'window', '_schedFillEditor',
    source + '\nreturn loadSchedulerStatus;')(
      document, async () => ({ ...status, mode_intl: '国际版无每日签到', enabled: false }),
      { VIEW_REALM: 'intl' }, () => {});
  await loadIntl();
  assert.strictEqual(elements.get('schedStatusText').textContent, '已暂停');
  assert.strictEqual(elements.get('btnToggleSched').textContent, '启用调度');
  assert.strictEqual(elements.get('schedDot').className, 'dot off');
});

test('排程设置：圆环 / cron 编辑器已移除，改为随机签到窗口编辑器', () => {
  // Qoder 遗留的 24 小时圆环 + cron：后端从未实现那份契约，不能留死 UI
  assert.doesNotMatch(html, /schedDialWrap|schedSummary|schCron|renderSchedDial|toggleSchedHour|switchSchedMode|_dialPath|_schedParse|jitter_secs/);
  assert.match(html, /id="schWinStart" type="time"/);
  assert.match(html, /id="schWinEnd" type="time"/);
  assert.match(html, /id="schJitter" type="number"/);
  assert.match(html, /onclick="saveSchedule\(this\)">保存排程</);
  assert.match(html, /postJSON\("\/scheduler\/config", body\)/);
});

test('排程编辑器：从 status 回填起止窗口与抖动，编辑中不被轮询覆盖', () => {
  const source = extract('function _schedFillEditor(s){', 'async function saveSchedule(btn){');
  const elements = new Map();
  const document = {
    getElementById: id => {
      if (!elements.has(id)) elements.set(id, {});
      return elements.get(id);
    },
  };
  const win = {};
  const fill = new Function('document', 'window', source + '\nreturn _schedFillEditor;')(document, win);
  fill({ checkin_window_start: '09:00', checkin_window_end: '22:00', checkin_pacing: { jitter: 75 } });
  assert.strictEqual(elements.get('schWinStart').value, '09:00');
  assert.strictEqual(elements.get('schWinEnd').value, '22:00');
  assert.strictEqual(elements.get('schJitter').value, 75);
  // 旧后端没有窗口字段：不覆盖已有值
  fill({ checkin_pacing: {} });
  fill(null);
  assert.strictEqual(elements.get('schWinStart').value, '09:00');
  assert.strictEqual(elements.get('schJitter').value, 75);
  // 用户正在编辑：轮询回填跳过
  win._schedDirty = true;
  fill({ checkin_window_start: '10:00', checkin_window_end: '11:00', checkin_pacing: { jitter: 12 } });
  assert.strictEqual(elements.get('schWinStart').value, '09:00');
  // 收起编辑器 = 放弃未保存的编辑，下次轮询恢复回填
  const editor = { style: { display: 'block' } };
  elements.set('schedEditor', editor);
  const toggle = new Function('document', 'window', source + '\nreturn toggleSchedEditor;')(document, win);
  toggle();
  assert.strictEqual(editor.style.display, 'none');
  assert.strictEqual(win._schedDirty, false);
  fill({ checkin_window_start: '10:00', checkin_window_end: '11:00', checkin_pacing: { jitter: 12 } });
  assert.strictEqual(elements.get('schWinStart').value, '10:00');
  assert.strictEqual(elements.get('schWinEnd').value, '11:00');
  assert.strictEqual(elements.get('schJitter').value, 12);
});

test('保存排程：前端拦截非法输入，合法时 POST /scheduler/config 并回读', async () => {
  // 终点取紧邻 saveSchedule 的下一行：再往后会夹进无关的顶层代码（含真正的 loadSchedulerStatus 声明，提升后遮蔽桩参数）
  const source = extract('async function saveSchedule(btn){', 'var INSIGHT_GRANTS = [];');
  const run = async (values, reply) => {
    const elements = new Map(Object.entries(values).map(([id, v]) => [id, { value: v }]));
    const btn = { disabled: false, textContent: '保存排程' };
    const calls = { posts: [], toasts: [], reloads: 0 };
    const win = { _schedDirty: true };
    const save = new Function('document', 'postJSON', 'toast', 'loadSchedulerStatus', 'window',
      source + '\nreturn saveSchedule;')(
      { getElementById: id => elements.get(id) },
      async (url, body) => {
        calls.posts.push({ url, body });
        if (reply instanceof Error) throw reply;
        return reply;
      },
      (msg, kind) => calls.toasts.push({ msg, kind }),
      async () => { calls.reloads += 1; },
      win);
    await save(btn);
    return { calls, btn, win };
  };
  // 非法输入：前端拦截，不发请求、不动按钮
  for (const [values, needle] of [
    [{ schWinStart: '', schWinEnd: '22:00', schJitter: '' }, 'HH:MM'],
    [{ schWinStart: '9am', schWinEnd: '22:00', schJitter: '' }, 'HH:MM'],
    [{ schWinStart: '22:00', schWinEnd: '09:00', schJitter: '' }, '不能早于起点'],
    [{ schWinStart: '09:00', schWinEnd: '22:00', schJitter: '-1' }, '非负秒数'],
    [{ schWinStart: '09:00', schWinEnd: '22:00', schJitter: 'abc' }, '非负秒数'],
  ]) {
    const { calls, btn } = await run(values, {});
    assert.deepStrictEqual(calls.posts, [], JSON.stringify(values));
    assert.strictEqual(calls.toasts.length, 1, JSON.stringify(values));
    assert.ok(calls.toasts[0].msg.includes(needle), calls.toasts[0].msg);
    assert.strictEqual(calls.toasts[0].kind, 'warn');
    assert.strictEqual(btn.disabled, false);
    assert.strictEqual(btn.textContent, '保存排程');
  }
  // 合法：抖动转数字；留空则不带该 key（服务端 = 不改）
  const status = { checkin_window_start: '09:30', checkin_window_end: '22:00', checkin_pacing: { jitter: 12 } };
  let r = await run({ schWinStart: '09:30', schWinEnd: '22:00', schJitter: '12' }, status);
  assert.deepStrictEqual(r.calls.posts, [{
    url: '/scheduler/config',
    body: { checkin_window_start: '09:30', checkin_window_end: '22:00', checkin_jitter: 12 },
  }]);
  assert.deepStrictEqual(r.calls.toasts, [{
    msg: '排程已保存：签到 09:30~22:00 随机（北京时间）· 账号间隔抖动 12s', kind: 'ok',
  }]);
  assert.strictEqual(r.calls.reloads, 1);
  assert.strictEqual(r.win._schedDirty, false);
  assert.strictEqual(r.btn.disabled, false);
  assert.strictEqual(r.btn.textContent, '保存排程');
  r = await run({ schWinStart: '10:00', schWinEnd: '10:00', schJitter: '' },
    { ...status, checkin_window_start: '10:00', checkin_window_end: '10:00', checkin_pacing: { jitter: 75 } });
  assert.deepStrictEqual(r.calls.posts[0].body, { checkin_window_start: '10:00', checkin_window_end: '10:00' });
  assert.ok(r.calls.toasts[0].msg.endsWith('账号间隔抖动 75s'), r.calls.toasts[0].msg);
  // 服务端 400：错误消息透出到 toast，按钮恢复，不回读
  r = await run({ schWinStart: '09:00', schWinEnd: '22:00', schJitter: '' },
    new Error('checkin_window_end 不能早于 checkin_window_start（不支持跨午夜）'));
  assert.deepStrictEqual(r.calls.toasts, [{
    msg: '保存失败: checkin_window_end 不能早于 checkin_window_start（不支持跨午夜）', kind: 'bad',
  }]);
  assert.strictEqual(r.calls.reloads, 0);
  assert.strictEqual(r.win._schedDirty, true);
  assert.strictEqual(r.btn.disabled, false);
  assert.strictEqual(r.btn.textContent, '保存排程');
});

console.log('');
console.log('dashboard issue regression');
console.log('  file      : ' + htmlPath);
console.log('  checks    : ' + passed + ' passed, ' + failures.length + ' failed');
if (failures.length) {
  failures.forEach(f => console.log('  FAIL      : ' + f.name + '\n               ' + f.message));
  process.exitCode = 1;
} else {
  console.log('  result    : OK');
}
