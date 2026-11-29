import assert from 'node:assert/strict';
import { describe, test as it } from 'node:test';

/** 本仓库的测试用 node:test + assert，不做 jest 风格断言；这里只补齐文件里用到的三个。 */
function expect(actual: unknown) {
  return {
    toEqual: (expected: unknown) => assert.deepEqual(actual, expected),
    toBe: (expected: unknown) => assert.equal(actual, expected),
    toHaveLength: (length: number) => assert.equal((actual as unknown[]).length, length),
  };
}

import { HermesActionMailbox } from './hermes-actions.ts';
import { HermesInteractionStore } from './hermes-interaction.ts';
import type { ActionInput } from './hermes-actions.ts';

function snapshot(overrides: Record<string, unknown> = {}) {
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
        last_event_time: 1,
      },
    ],
    requests: [
      {
        bridge_epoch: 'epoch-1',
        profile_id: 'default',
        session_id: 's1',
        request_id: 'r1',
        kind: 'clarify',
        status: 'waiting',
        created: 1,
        active: true,
        title: '方案一',
        revision: 2,
        question: {
          question_id: 'q0',
          text: '方案一：是否采用 React？',
          index: 1,
          total: 2,
          options: [{ option_id: 'q0:0', label: '是' }],
        },
      },
    ],
    pending_total: 1,
    truncated: false,
    active_request_id: 'r1',
    pinned_session_id: null,
    ...overrides,
  };
}

function setup() {
  const store = new HermesInteractionStore({ staleMs: 30_000 });
  const lease = store.issueLease();
  store.publish({ lease, epoch: 'epoch-1', revision: 3, snapshot: snapshot() });
  const mailbox = new HermesActionMailbox({ store });
  return { store, lease, mailbox };
}

function answerAction(overrides: Partial<ActionInput> = {}): ActionInput {
  return {
    action_id: 'a1',
    bridge_epoch: 'epoch-1',
    revision: 3,
    profile_id: 'default',
    session_id: 's1',
    kind: 'answer',
    request_id: 'r1',
    question_id: 'q0',
    option_id: 'q0:0',
    ...overrides,
  };
}

describe('HermesActionMailbox', () => {
  it('收下带完整身份的回答，并在 take 时交给唯一消费者', () => {
    const { mailbox } = setup();
    expect(mailbox.submit(answerAction())).toEqual({ outcome: 'accepted' });
    const taken = mailbox.take();
    expect(taken.ok).toBe(true);
    expect(taken.actions.map((action) => action.action_id)).toEqual(['a1']);
    expect(mailbox.take().actions).toEqual([]);
  });

  it('同一 action_id 第二次提交是 duplicate，不会重复结算', () => {
    const { mailbox } = setup();
    mailbox.submit(answerAction());
    expect(mailbox.submit(answerAction())).toEqual({ outcome: 'duplicate' });
    expect(mailbox.take().actions).toHaveLength(1);
  });

  it('bridge epoch 不符当作 stale（Gateway 重启后的旧界面）', () => {
    const { mailbox } = setup();
    expect(mailbox.submit(answerAction({ bridge_epoch: 'epoch-0' }))).toEqual({
      outcome: 'stale',
      message: 'bridge-epoch',
    });
  });

  it('旧 revision 与超前 revision 都拒绝，避免拿旧界面点新题', () => {
    const { mailbox } = setup();
    expect(mailbox.submit(answerAction({ revision: 0 })).outcome).toBe('stale');
    expect(mailbox.submit(answerAction({ revision: 9 })).message).toBe('revision-ahead');
  });

  it('question_id 与当前题不符：上一题的点击不能答下一题', () => {
    const { mailbox } = setup();
    expect(mailbox.submit(answerAction({ question_id: 'q9' }))).toEqual({
      outcome: 'stale',
      message: 'question-moved',
    });
  });

  it('请求已经不在快照里就是 stale（原生先答 / 超时）', () => {
    const { mailbox } = setup();
    expect(mailbox.submit(answerAction({ request_id: 'r9' }))).toEqual({
      outcome: 'stale',
      message: 'request-gone',
    });
  });

  it('native_only 请求不许结构化作答', () => {
    const { store, mailbox } = setup();
    const lease = store.issueLease();
    store.publish({
      lease,
      epoch: 'epoch-1',
      revision: 4,
      snapshot: snapshot({
        revision: 4,
        requests: [
          {
            bridge_epoch: 'epoch-1',
            profile_id: 'default',
            session_id: 's1',
            request_id: 'r1',
            kind: 'clarify',
            status: 'native_only',
            created: 1,
            active: true,
            title: '开放式',
            revision: 2,
          },
        ],
      }),
    });
    expect(mailbox.submit(answerAction({ revision: 4 }))).toEqual({
      outcome: 'rejected',
      message: 'native-only',
    });
  });

  it('字段缺失 / 未知 kind / 过长 id 一律 rejected', () => {
    const { mailbox } = setup();
    expect(mailbox.submit(answerAction({ option_id: '' })).message).toBe('bad-option_id');
    expect(mailbox.submit(answerAction({ kind: 'shell' as never })).message).toBe('bad-kind');
    expect(mailbox.submit(answerAction({ action_id: 'x'.repeat(200) })).message).toBe('bad-action_id');
  });

  it('邮箱满了返回 busy，不静默丢动作', () => {
    const store = new HermesInteractionStore();
    const lease = store.issueLease();
    store.publish({ lease, epoch: 'epoch-1', revision: 3, snapshot: snapshot() });
    const mailbox = new HermesActionMailbox({ store, capacity: 1 });
    expect(mailbox.submit(answerAction({ action_id: 'a1' })).outcome).toBe('accepted');
    expect(mailbox.submit(answerAction({ action_id: 'a2' }))).toEqual({
      outcome: 'rejected',
      message: 'busy',
    });
  });

  it('租约失效后消费者取不到动作（换进程了）', () => {
    const { store, lease, mailbox } = setup();
    mailbox.submit(answerAction());
    store.issueLease(); // 新桥领走租约，老消费者作废
    const taken = mailbox.take(lease);
    expect(taken.ok).toBe(false);
    expect(taken.reason).toBe('no-lease');
    expect(taken.actions).toEqual([]);
  });

  it('快照不可用时拒收，不假装收下', () => {
    const store = new HermesInteractionStore();
    const mailbox = new HermesActionMailbox({ store });
    expect(mailbox.submit(answerAction()).outcome).toBe('unavailable');
  });

  it('心跳过期（Gateway 挂了）同样拒收：不把回答丢进没人消费的队列', () => {
    let now = 1_000;
    const store = new HermesInteractionStore({ staleMs: 30_000, now: () => now });
    const lease = store.issueLease();
    store.publish({ lease, epoch: 'epoch-1', revision: 3, snapshot: snapshot() });
    const mailbox = new HermesActionMailbox({ store });
    now += 11_000; // 桥每 5s 续一次心跳，这里连丢两拍
    expect(mailbox.submit(answerAction())).toEqual({ outcome: 'unavailable', message: 'bridge-stale' });
    expect(mailbox.pending).toBe(0);
  });

  it('回执按有界队列保存，最近的在前', () => {
    const { mailbox } = setup();
    expect(
      mailbox.record([
        { action_id: 'a1', status: 'submitted', at: 10 },
        { action_id: 'b1', status: 'nonsense' as never, at: 11 },
      ]),
    ).toBe(1);
    expect(mailbox.receipts()).toEqual([{ action_id: 'a1', status: 'submitted', at: 10 }]);
  });
});
