/** Interaction Center 面板纯逻辑：挑题、排队、组动作、话术，都不许把「已发送」说成「已作答」。 */
import assert from 'node:assert/strict';
import { describe, test } from 'node:test';
import type { InteractionSnapshot } from './hermes-interaction.ts';
import {
  actionStage,
  buildAnswerAction,
  buildPinAction,
  nextActionId,
  pendingRequests,
  pickActiveRequest,
  receiptStage,
  sessionRows,
  snapshotSummary,
} from './hermes-interaction-view.ts';

function request(overrides: Partial<InteractionSnapshot['requests'][number]> = {}) {
  return {
    bridge_epoch: 'epoch-1',
    profile_id: 'default',
    session_id: 's1',
    request_id: 'r1',
    kind: 'clarify',
    status: 'waiting' as const,
    created: 100,
    active: false,
    title: '项目 A',
    revision: 3,
    question: {
      question_id: 'q0',
      text: '请选择前端技术框架',
      index: 1,
      total: 2,
      options: [
        { option_id: 'q0:0', label: 'React' },
        { option_id: 'q0:1', label: 'Vue' },
      ],
    },
    ...overrides,
  };
}

function snapshot(overrides: Partial<InteractionSnapshot> = {}): InteractionSnapshot {
  return {
    version: 1,
    bridge_epoch: 'epoch-1',
    revision: 3,
    sessions: [
      {
        profile_id: 'default',
        session_id: 's1',
        title: '项目 A',
        status: 'waiting',
        pending_count: 1,
        last_event_time: 100,
      },
      {
        profile_id: 'default',
        session_id: 's2',
        title: '项目 B',
        status: 'working',
        pending_count: 0,
        last_event_time: 90,
      },
    ],
    requests: [request()],
    pending_total: 1,
    truncated: false,
    active_request_id: 'r1',
    pinned_session_id: null,
    pinned_sessions: [],
    ...overrides,
  };
}

describe('挑当前请求', () => {
  test('认服务端给的 active_request_id', () => {
    const snap = snapshot({
      requests: [request({ request_id: 'r1', created: 100 }), request({ request_id: 'r2', created: 50 })],
      active_request_id: 'r1',
    });
    assert.equal(pickActiveRequest(snap)?.request_id, 'r1');
  });

  test('active 指向的请求消失时退回最早到达的那条', () => {
    const snap = snapshot({
      requests: [request({ request_id: 'r1', created: 100 }), request({ request_id: 'r2', created: 50 })],
      active_request_id: 'r9',
    });
    assert.equal(pickActiveRequest(snap)?.request_id, 'r2');
  });

  test('只认 clarify：后台工具事件与 native_only 都上不了台面', () => {
    const snap = snapshot({
      requests: [
        request({ request_id: 'r0', kind: 'tool', created: 1 }),
        request({ request_id: 'r1', status: 'native_only', created: 2 }),
      ],
      active_request_id: null,
    });
    assert.equal(pickActiveRequest(snap), null);
  });

  test('空快照不炸', () => {
    assert.equal(pickActiveRequest(null), null);
    assert.equal(pickActiveRequest(snapshot({ requests: [] })), null);
  });
});

describe('待处理列表', () => {
  test('排掉当前题与 native_only，按到达时间排', () => {
    const snap = snapshot({
      requests: [
        request({ request_id: 'r1', created: 100 }),
        request({ request_id: 'r2', created: 30 }),
        request({ request_id: 'r3', created: 20, status: 'native_only' }),
        request({ request_id: 'r4', created: 10 }),
      ],
    });
    assert.deepEqual(
      pendingRequests(snap).map((entry) => entry.request_id),
      ['r4', 'r2'],
    );
  });
});

describe('会话行', () => {
  test('等待回答的排前面，图钉只标记不重排', () => {
    const rows = sessionRows(snapshot({ pinned_sessions: ['default|s2'] }));
    assert.deepEqual(
      rows.map((row) => [row.key, row.status_label, row.pinned]),
      [
        ['default|s1', '等待回答', false],
        ['default|s2', '执行中', true],
      ],
    );
  });

  test('头部摘要带会话数与待处理数', () => {
    assert.equal(snapshotSummary(snapshot()), '2 个会话 · 1 个待处理');
    assert.equal(snapshotSummary(snapshot({ truncated: true })), '2 个会话 · 1 个待处理 · 已截断');
    assert.equal(snapshotSummary(null), '暂无快照');
  });
});

describe('组动作', () => {
  test('answer 带上四级身份与当前题的 option_id', () => {
    const snap = snapshot();
    const payload = buildAnswerAction(snap, snap.requests[0], 'q0:1', 'act-1');
    assert.deepEqual(payload, {
      action_id: 'act-1',
      bridge_epoch: 'epoch-1',
      revision: 3,
      profile_id: 'default',
      session_id: 's1',
      kind: 'answer',
      request_id: 'r1',
      question_id: 'q0',
      option_id: 'q0:1',
    });
  });

  test('不在这一版里的选项 / 没有题面 / epoch 对不上，一律不给载荷', () => {
    const snap = snapshot();
    assert.equal(buildAnswerAction(snap, snap.requests[0], 'q0:9', 'act-1'), null);
    assert.equal(buildAnswerAction(snap, { ...snap.requests[0], question: undefined }, 'q0:0', 'act-1'), null);
    assert.equal(buildAnswerAction(snap, { ...snap.requests[0], bridge_epoch: 'old-epoch' }, 'q0:0', 'act-1'), null);
  });

  test('pin 只钉会话，不带 request_id', () => {
    const payload = buildPinAction(snapshot(), { profile_id: 'default', session_id: 's2' }, 'pin', 'act-2');
    assert.deepEqual(payload, {
      action_id: 'act-2',
      bridge_epoch: 'epoch-1',
      revision: 3,
      profile_id: 'default',
      session_id: 's2',
      kind: 'pin',
    });
  });

  test('动作 id 稳定可读、同参数同结果', () => {
    assert.equal(nextActionId('pet', 1700000000000, 0.5), nextActionId('pet', 1700000000000, 0.5));
    assert.ok(nextActionId('pet', 1700000000000, 0.5).startsWith('pet-'));
  });
});

describe('话术不撒谎', () => {
  test('accepted 只说发送与接收，不说已回答', () => {
    const text = actionStage('accepted');
    assert.match(text, /等 Hermes 确认/);
    assert.doesNotMatch(text, /已回答|已作答|答好了/);
  });

  test('stale / rejected 明说作废并带上理由', () => {
    assert.match(actionStage('stale', 'question-moved'), /作废.*question-moved/);
    assert.match(actionStage('rejected', 'native-only'), /没有接受.*native-only/);
    assert.match(actionStage(null), /未知/);
  });

  test('回执才决定最终态', () => {
    assert.match(receiptStage('submitted'), /已提交/);
    assert.match(receiptStage('rejected'), /没有接受/);
    assert.match(receiptStage(undefined), /等 Hermes 确认/);
  });
});
