#!/usr/bin/env node
/**
 * test_issue_checkin_center.js — 「签到与福利中心」看板渲染回归（只读 dashboard.html）
 *
 * 把 dashboard.html 里真实的 renderGrowthTasks / loadVmState / fmtCredits 抠出来，
 * 喂给一个桩 DOM 跑，断言四张卡实际写进页面的文字。不启动网关、不联网。
 *
 * 此前的问题（本套件逐条钉住）：
 *   · 连续签到天数恒为 0 天（后端写死）—— 这里只保证前端照实渲染后端的 streak_days；
 *   · 「Pro 福利包」卡片永远是「待确认」—— Trae 没有这个东西，卡片改为「今日签到」；
 *   · 虚拟化检测：网关没给结论（available=false）时被渲染成「物理机」。
 *
 * 运行：node test_issue_checkin_center.js
 * 退出码：0 = 全通过；1 = 有失败。
 */
'use strict';

const fs = require('fs');
const path = require('path');
const assert = require('assert');

const htmlPath = path.join(__dirname, 'dashboard.html');
const html = fs.readFileSync(htmlPath, 'utf8');
let passed = 0;
const failures = [];

function check(name, fn) {
  try {
    fn();
    passed += 1;
  } catch (err) {
    failures.push({ name, message: (err && err.message) || String(err) });
  }
}

/** 抠出一个顶层函数：从 marker 到第一个顶格的 '}'（函数体内的缩进都 ≥ 2 空格）。 */
function extractFn(marker) {
  const start = html.indexOf(marker);
  assert.ok(start >= 0, 'missing function: ' + marker);
  const end = html.indexOf('\n}', start);
  assert.ok(end > start, 'unterminated function: ' + marker);
  return html.slice(start, end + 2);
}

function esc(value) {
  return String(value).replace(/&/g, '&amp;').replace(/</g, '&lt;')
    .replace(/>/g, '&gt;').replace(/"/g, '&quot;');
}

/** 桩 DOM：按 id 记录 textContent / innerHTML / title。 */
function makeDom() {
  const nodes = {};
  const get = id => nodes[id] || (nodes[id] = { id, textContent: '', innerHTML: '', title: '' });
  return { nodes, getElementById: get, querySelector: sel => get(sel) };
}

function load(getJSON) {
  const dom = makeDom();
  const src = [
    extractFn('function fmtCredits(v){'),
    extractFn('function renderGrowthTasks(r){'),
    extractFn('async function loadVmState(force){'),
  ].join('\n');
  const api = new Function(
    'document', 'esc', 'renderCodePanel', 'getJSON', 'CURRENT_GROWTH_UID',
    src + '\nreturn { renderGrowthTasks: renderGrowthTasks, fmtCredits: fmtCredits, ' +
          'loadVmState: loadVmState };'
  )(dom, esc, function() {}, getJSON, 'all');
  return Object.assign({ nodes: dom.nodes }, api);
}

/** 单个国内版账号、今天已签：后端 /tasks 的真实形状（数值取自 2026-11-25 实测）。 */
function checkedInSummary(overrides) {
  return Object.assign({
    mode: null, energy: 1969.47, credits: { remain: 1969.47 },
    streak_days: 1, streak_end: '2026-11-25', streak_alive: true, streak_today: true,
    checkin: { supported: true, state: 'checked_in', detail: '今日已签到，签到积分已到账',
               extra_credits: 100, credits: 100, total: 1, checked_in_count: 1 },
    entitlement: { ok: 1, remain: 1969.47, total: 2600, consumed: 630.53 },
    credit_packs_count: 4,
  }, overrides || {});
}

function render(summary) {
  const view = load(() => Promise.resolve({}));
  view.renderGrowthTasks({ tasks: [], summary: summary, accounts: [] });
  return view.nodes;
}

/* ------------------------------ fmtCredits ------------------------------ */
check('fmtCredits 保留两位小数、整数不带小数点、浮点误差不外泄', () => {
  const view = load(() => Promise.resolve({}));
  assert.strictEqual(view.fmtCredits(1969.47), '1969.47');
  assert.strictEqual(view.fmtCredits(3069.9399999999996), '3069.94');
  assert.strictEqual(view.fmtCredits(100), '100');
  assert.strictEqual(view.fmtCredits(0), '0');
});

/* --------------------------- 单账号：今天已签 --------------------------- */
check('国内版账号：连续天数 / 积分余额 / 今日签到都照实渲染', () => {
  const n = render(checkedInSummary());
  assert.strictEqual(n.stkDays.textContent, '1 天');
  assert.strictEqual(n.stkLabel.textContent, '连续签到天数');
  assert.strictEqual(n.stkDays.title, '最近签到：2026-11-25');
  assert.strictEqual(n.nrgBalance.textContent, '1969.47');
  assert.strictEqual(n.nrgLabel.textContent, '积分额度余额');
  assert.ok(n.nrgBalance.title.indexOf('已用 630.53 / 2600') >= 0, n.nrgBalance.title);
  assert.ok(n.nrgBalance.title.indexOf('4 个福利积分包') >= 0, n.nrgBalance.title);
  assert.ok(n.catState.innerHTML.indexOf('今日已签到') >= 0, n.catState.innerHTML);
  assert.strictEqual(n.catDesc.textContent, '今日 +100 积分已到账');
});

check('没有连续签到记录：0 天并说明从今天开始算', () => {
  const n = render(checkedInSummary({
    streak_days: 0, streak_end: '', streak_alive: false, streak_today: false,
    checkin: { supported: true, state: 'pending' },
  }));
  assert.strictEqual(n.stkDays.textContent, '0 天');
  assert.strictEqual(n.stkDays.title, '还没有连续签到记录，今天签到后开始计算');
});

check('连续到昨天、今天还没签：天数保留并提示今天待签', () => {
  const n = render(checkedInSummary({
    streak_days: 8, streak_end: '2026-11-24', streak_alive: true, streak_today: false,
    checkin: { supported: true, state: 'pending' },
  }));
  assert.strictEqual(n.stkDays.textContent, '8 天');
  assert.strictEqual(n.stkDays.title, '已连续签到到昨天，今天还没签');
  assert.ok(n.catState.innerHTML.indexOf('今日未签到') >= 0, n.catState.innerHTML);
  assert.strictEqual(n.catDesc.textContent, '点击「领取全部福利」立即签到');
});

check('状态待刷新：显示「待刷新」而不是编造结论', () => {
  const n = render(checkedInSummary({
    checkin: { supported: true, state: 'unknown', detail: '签到状态待刷新（上次查询 无记录）' },
  }));
  assert.ok(n.catState.innerHTML.indexOf('待刷新') >= 0, n.catState.innerHTML);
  assert.ok(n.catDesc.textContent.indexOf('待刷新') >= 0, n.catDesc.textContent);
});

/* ------------------------------ 余额口径 ------------------------------ */
check('真·归零显示 0，与「未知」严格区分', () => {
  const n = render(checkedInSummary({ energy: 0, credits: { remain: 0 },
                                      entitlement: { ok: 1, remain: 0, total: 500, consumed: 500 } }));
  assert.strictEqual(n.nrgBalance.textContent, '0');
  assert.strictEqual(n.nrgLabel.textContent, '积分额度余额');
});

check('旧网关契约：余额未知显示「未知」并带原因（不能显示 0）', () => {
  const n = render(checkedInSummary({ energy: null, credits: { remain: null },
                                      credits_unknown: true,
                                      energy_note: '余额未知（等待下次成功刷新）' }));
  assert.ok(n.nrgBalance.innerHTML.indexOf('未知') >= 0, n.nrgBalance.innerHTML);
  assert.ok(n.nrgBalance.innerHTML.indexOf('余额未知') >= 0, n.nrgBalance.innerHTML);
  assert.strictEqual(n.nrgLabel.textContent, '积分额度余额（未知）');
});

check('国际版美元计费：显示「不适用」，签到卡片显示「不支持」', () => {
  const n = render(checkedInSummary({
    energy: null, credits: { remain: null }, energy_inapplicable: true,
    energy_note: '国际版按美元/请求计费，上游不提供积分余额',
    streak_days: 0, streak_end: '', streak_alive: false, streak_today: null,
    checkin: { supported: false, state: 'unsupported', detail: '国际版没有每日签到接口' },
    entitlement: { ok: 1, remain: 0, total: 0 },
  }));
  assert.ok(n.nrgBalance.innerHTML.indexOf('不适用') >= 0, n.nrgBalance.innerHTML);
  assert.strictEqual(n.nrgLabel.textContent, '积分额度余额（不适用）');
  assert.strictEqual(n.stkDays.textContent, '—');
  assert.strictEqual(n.stkLabel.textContent, '连续签到天数（仅国内版）');
  assert.ok(n.catState.innerHTML.indexOf('不支持') >= 0, n.catState.innerHTML);
  assert.strictEqual(n.catDesc.textContent, '国际版没有每日签到接口');
});

/* ------------------------------ 批量视图 ------------------------------ */
check('批量视图：全部已签，国际版账号按原因排除并写进标签', () => {
  const n = render(checkedInSummary({
    mode: 'all', energy: 6264.57, credits: { remain: 6264.57 },
    streak_days: 8, streak_today: true, streak_end: '2026-11-25',
    credits_unknown_accounts: ['1000000000000000001'],
    credits_excluded: [{ uid: '1000000000000000001', inapplicable: true,
                         reason: '国际版按美元/请求计费，上游不提供积分余额' }],
    checkin: { supported: true, state: 'all_done', total: 3, checked_in_count: 3 },
    entitlement: { ok: 3, remain: 6264.57, total: 8000, consumed: 1735.43 },
  }));
  assert.strictEqual(n.nrgBalance.textContent, '6264.57');
  assert.strictEqual(n.nrgLabel.textContent, '合计积分余额（已排除 1 个无积分余额账号）');
  assert.ok(n.nrgLabel.title.indexOf('10000000') >= 0, n.nrgLabel.title);
  assert.strictEqual(n.stkLabel.textContent, '连续签到（批量视图，取最长）');
  assert.strictEqual(n.stkDays.textContent, '8 天');
  assert.ok(n.catState.innerHTML.indexOf('今日已全部签到') >= 0, n.catState.innerHTML);
  assert.strictEqual(n.catDesc.textContent, '3 个国内版账号今日都已签到');
});

check('批量视图：部分未签显示进度，未知账号与不适用账号分开计数', () => {
  const n = render(checkedInSummary({
    mode: 'all', energy: 1969.47, credits: { remain: 1969.47 },
    credits_unknown_accounts: ['intl-1', 'cn-x'],
    credits_excluded: [{ uid: 'intl-1', inapplicable: true, reason: 'r1' },
                       { uid: 'cn-x', inapplicable: false, reason: 'r2' }],
    checkin: { supported: true, state: 'mixed', total: 3, checked_in_count: 1 },
  }));
  assert.ok(n.catState.innerHTML.indexOf('已签 1 / 3') >= 0, n.catState.innerHTML);
  assert.ok(n.catDesc.textContent.indexOf('还有 2 个国内版账号今日未签到') >= 0, n.catDesc.textContent);
  assert.strictEqual(n.nrgLabel.textContent,
    '合计积分余额（已排除 1 个未知账号，已排除 1 个无积分余额账号）');
});

check('批量视图：旧网关只给 credits_unknown_accounts 时标签仍然成立', () => {
  const n = render(checkedInSummary({ mode: 'all', credits_unknown_accounts: ['a', 'b'] }));
  assert.strictEqual(n.nrgLabel.textContent, '合计积分余额（已排除 2 个未知账号）');
  const clean = render(checkedInSummary({ mode: 'all' }));
  assert.strictEqual(clean.nrgLabel.textContent, '合计积分余额（全部账号）');
});

/* ---------------------------- 虚拟化检测卡片 ---------------------------- */
(async () => {
  await (async () => {
    const view = load(() => Promise.resolve({
      available: false, is_vm: null, vm: null, note: '虚拟化检测失败：boom',
    }));
    await view.loadVmState(false);
    check('网关没给出结论时显示「不可用」，绝不默认「物理机」', () => {
      const n = view.nodes;
      assert.ok(n.vmState.innerHTML.indexOf('不可用') >= 0, n.vmState.innerHTML);
      assert.ok(n.vmState.innerHTML.indexOf('物理机') < 0, n.vmState.innerHTML);
      assert.strictEqual(n.vmDesc.textContent, '本机虚拟化检测（不可用）');
      assert.strictEqual(n.vmEvidence.textContent, '虚拟化检测失败：boom');
    });
  })();

  await (async () => {
    const view = load(() => Promise.resolve({
      available: true, is_vm: false, source: 'local', bridge_available: false,
      evidence: ['处理器型号：13th Gen Intel(R) Core(TM) i5-13600KF',
                 '系统制造商/型号：Gigabyte Technology Co., Ltd. B760M AORUS PRO DDR4',
                 '检测到 VMBus（Hyper-V/VBS/WSL2 开启后物理机也会有，不作为虚拟机依据）'],
      summary: '未检测到虚拟化运行环境（物理机）；以上为本机交叉校验结果',
    }));
    await view.loadVmState(true);
    check('物理机：显示结论与交叉校验证据', () => {
      const n = view.nodes;
      assert.ok(n.vmState.innerHTML.indexOf('物理机') >= 0, n.vmState.innerHTML);
      assert.ok(n.vmState.innerHTML.indexOf('虚拟机') < 0, n.vmState.innerHTML);
      assert.ok(n.vmEvidence.innerHTML.indexOf('本机交叉校验') >= 0, n.vmEvidence.innerHTML);
      assert.ok(n.vmEvidence.innerHTML.indexOf('Gigabyte') >= 0, n.vmEvidence.innerHTML);
      assert.ok(n.cardVmState.title.indexOf('物理机') >= 0, n.cardVmState.title);
    });
  })();

  await (async () => {
    const view = load(() => Promise.resolve({
      available: true, is_vm: true, source: 'local', level: '未知', brand_cn: 'VMware',
      evidence: ['系统制造商/型号：VMware, Inc. VMware Virtual Platform', '检测到来宾系统驱动：vmci.sys'],
    }));
    await view.loadVmState(false);
    check('虚拟机：显示平台名与风险档位', () => {
      const n = view.nodes;
      assert.ok(n.vmState.innerHTML.indexOf('虚拟机') >= 0, n.vmState.innerHTML);
      assert.ok(n.vmState.innerHTML.indexOf('VMware') >= 0, n.vmState.innerHTML);
      assert.strictEqual(n.vmDesc.textContent, '本机虚拟化检测 · 风险档位 未知');
      assert.ok(n.vmEvidence.innerHTML.indexOf('来宾系统驱动') >= 0, n.vmEvidence.innerHTML);
    });
  })();

  await (async () => {
    const view = load(() => Promise.reject(new Error('404')));
    await view.loadVmState(false);
    check('旧网关进程（404）：提示需重启网关', () => {
      const n = view.nodes;
      assert.ok(n.vmState.innerHTML.indexOf('需重启网关') >= 0, n.vmState.innerHTML);
    });
  })();

  /* --------------------- 新页面 × 旧网关进程（重启前） --------------------- */
check('页面先于网关更新：签到卡片提示「需重启网关」，不冒充「不支持」或「仅国内版」', () => {
  // dashboard.html 每次请求都从磁盘读，Python 改动要重启才生效：旧 /tasks 没有 checkin 视图
  const n = render({ mode: null, energy: null, credits: { remain: null },
                     credits_unknown: true, streak_days: 0,
                     energy_note: '余额未知（上游未提供余额字段或刷新失败，等待下次成功刷新）' });
  assert.ok(n.stkDays.innerHTML.indexOf('需重启网关') >= 0, n.stkDays.innerHTML);
  assert.strictEqual(n.stkLabel.textContent, '连续签到天数（需重启网关）');
  assert.ok(n.catState.innerHTML.indexOf('需重启网关') >= 0, n.catState.innerHTML);
  assert.strictEqual(n.catDesc.textContent, '当前网关进程版本较旧，重启后显示今日签到状态');
  assert.ok(n.catState.innerHTML.indexOf('不支持') < 0, n.catState.innerHTML);
  assert.ok(n.nrgBalance.innerHTML.indexOf('未知') >= 0, n.nrgBalance.innerHTML);
  assert.ok(n.nrgBalance.innerHTML.indexOf('版本较旧') >= 0, n.nrgBalance.innerHTML);
});

check('没有任何账号（summary 为空）时保持占位，不误报需重启', () => {
  const n = render({});
  assert.ok(n.stkDays.innerHTML.indexOf('需重启网关') < 0, n.stkDays.innerHTML);
  assert.ok(n.catState.innerHTML.indexOf('需重启网关') < 0, n.catState.innerHTML);
});

/* ------------------------------ 静态契约 ------------------------------ */
  check('「Pro 福利包」遗留文案与永远不变的「待确认」卡片已移除', () => {
    ['Pro 福利包状态', '仅领 Pro 福利包', 'Pro 包可领取', '领取福利包',
     '点击「领取福利包」检查资格', '一次性福利，不可重复领取'].forEach(token => {
      assert.ok(html.indexOf(token) < 0, 'stale token still present: ' + token);
    });
    assert.ok(html.indexOf('id="catDesc">今日签到</div>') >= 0, 'card 3 must default to 今日签到');
    assert.ok(html.indexOf('仅刷新权益余额') >= 0, 'button must describe what /tasks/travel does');
  });

  check('既有契约函数与路由保持不变', () => {
    ['async function runGrowthTasks(btn)', 'async function triggerCatTravel(btn)',
     'postJSON("/tasks/run", payload)', 'postJSON("/tasks/travel", payload)',
     "getJSON('/diag/vm'", 'async function loadGrowthTasks(opts)'].forEach(token => {
      assert.ok(html.indexOf(token) >= 0, 'missing token: ' + token);
    });
  });

  check('「领取全部福利」的提示如实转述结果，不再把刷新说成领到了 Pro 包', () => {
    const start = html.indexOf('async function runGrowthTasks(btn)');
    const end = html.indexOf('\n}', start);
    const body = html.slice(start, end);
    assert.ok(body.indexOf('签到到账 +') >= 0, 'toast must report credited credits');
    assert.ok(body.indexOf('今日已签到') >= 0, 'toast must report already-checked-in');
    assert.ok(body.indexOf('签到未成功') >= 0, 'toast must report failures');
    ['Pro 福利包', 'Pro 包', 'Pro:', '活动新增'].forEach(token => {
      assert.ok(body.indexOf(token) < 0, 'runGrowthTasks must not mention: ' + token);
    });
  });

  check('账号行显示后端提供的签到状态', () => {
    const badge = new Function(extractFn('function checkinBadge(a){') + '\nreturn checkinBadge;')();
    const cn = checkinState => badge({ realm: 'cn', checkinState });
    assert.match(cn('checked_in'), /ck-badge done.*今日已签到/);
    assert.match(cn('pending'), /ck-badge pending.*今日未签到/);
    assert.match(cn('unknown'), /待刷新/);
    assert.match(cn(undefined), /待刷新/);
    assert.match(cn('disabled'), /未开放/);
    assert.equal(badge({ realm: 'intl', checkinState: 'unsupported' }), '');
  });

  console.log('');
  console.log('check-in center dashboard regression');
  console.log('  file      : ' + htmlPath);
  console.log('  checks    : ' + passed + ' passed, ' + failures.length + ' failed');
  if (failures.length) {
    failures.forEach(f => console.log('  FAIL      : ' + f.name + '\n               ' + f.message));
    process.exitCode = 1;
  } else {
    console.log('  result    : OK');
  }
})().catch(err => {
  console.error(err);
  process.exitCode = 1;
});
