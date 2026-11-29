/**
 * Interaction 快照投影（src/host/hermes-interaction.ts）的契约测试：
 * 租约、代次、版本三道门必须全都过才覆盖快照；过期读出来一律不可用。
 */
import assert from 'node:assert/strict';
import { describe, test } from 'node:test';

import { DEFAULT_STALE_MS, HermesInteractionStore } from './hermes-interaction.ts';

function snapshot(revision: number, extra: Record<string, unknown> = {}) {
  return {
    version: 1,
    bridge_epoch: 'abcd1234ef56',
    revision,
    sessions: [],
    requests: [],
    pending_total: 0,
    truncated: false,
    active_request_id: null,
    pinned_session_id: null,
    ...extra,
  };
}

/** 可控时钟 + 固定租约，避免测试里出现随机值。 */
function store(options: { staleMs?: number } = {}) {
  let clock = 1_000;
  let seq = 0;
  const events: { available: boolean; revision: number }[] = [];
  const instance = new HermesInteractionStore({
    now: () => clock,
    newLease: () => `lease-${++seq}`,
    staleMs: options.staleMs,
    onChange: (available, revision) => events.push({ available, revision }),
  });
  return {
    instance,
    events,
    advance: (ms: number) => {
      clock += ms;
    },
  };
}

describe('HermesInteractionStore —— 租约与版本', () => {
  test('没有租约就不收', () => {
    const { instance } = store();
    const out = instance.publish({ lease: '', epoch: 'e1', revision: 1, snapshot: snapshot(1) });
    assert.equal(out.outcome, 'rejected');
    assert.equal(instance.read().available, false);
  });

  test('领了租约才收，读回来带着题面', () => {
    const { instance } = store();
    const lease = instance.issueLease();
    const body = snapshot(1, {
      requests: [
        {
          bridge_epoch: 'abcd1234ef56',
          profile_id: 'default',
          session_id: 's1',
          request_id: 'r1',
          kind: 'clarify',
          status: 'waiting',
          created: 1,
          active: true,
          title: '端口？',
          revision: 1,
          question: {
            question_id: 'q0',
            text: '用哪个端口？',
            index: 1,
            total: 1,
            options: [{ option_id: 'o0', label: '3080' }],
          },
        },
      ],
    });
    assert.equal(instance.publish({ lease, epoch: 'e1', revision: 1, snapshot: body }).outcome, 'accepted');
    const read = instance.read();
    assert.equal(read.available, true);
    assert.equal(read.snapshot?.requests[0]?.question?.text, '用哪个端口？');
  });

  test('重复上报同一版本：duplicate，不重复写信号', () => {
    const { instance, events } = store();
    const lease = instance.issueLease();
    instance.publish({ lease, epoch: 'e1', revision: 3, snapshot: snapshot(3) });
    const before = events.length;
    const out = instance.publish({ lease, epoch: 'e1', revision: 3, snapshot: snapshot(3) });
    assert.equal(out.outcome, 'duplicate');
    assert.equal(events.length, before);
  });

  test('版本倒退：stale，快照不动', () => {
    const { instance } = store();
    const lease = instance.issueLease();
    instance.publish({ lease, epoch: 'e1', revision: 5, snapshot: snapshot(5) });
    const out = instance.publish({ lease, epoch: 'e1', revision: 4, snapshot: snapshot(4) });
    assert.equal(out.outcome, 'stale');
    assert.equal(instance.read().revision, 5);
  });

  test('新租约让老进程上报失效', () => {
    const { instance } = store();
    const oldLease = instance.issueLease();
    const newLease = instance.issueLease();
    const out = instance.publish({ lease: oldLease, epoch: 'e1', revision: 9, snapshot: snapshot(9) });
    assert.equal(out.outcome, 'stale');
    assert.equal(
      instance.publish({ lease: newLease, epoch: 'e1', revision: 1, snapshot: snapshot(1) }).outcome,
      'accepted',
    );
  });

  test('换代次（Gateway 重启）允许版本号重置', () => {
    const { instance } = store();
    const lease = instance.issueLease();
    instance.publish({ lease, epoch: 'e-old', revision: 42, snapshot: snapshot(42) });
    const out = instance.publish({
      lease,
      epoch: 'e-new',
      revision: 1,
      snapshot: snapshot(1, { bridge_epoch: 'ffff00001111' }),
    });
    assert.equal(out.outcome, 'accepted');
    assert.equal(instance.read().snapshot?.bridge_epoch, 'ffff00001111');
  });

  test('版本不认的快照直接拒绝', () => {
    const { instance } = store();
    const lease = instance.issueLease();
    const out = instance.publish({ lease, epoch: 'e1', revision: 1, snapshot: { ...snapshot(1), version: 99 } });
    assert.equal(out.outcome, 'rejected');
    assert.match(out.message ?? '', /version/);
  });
});

describe('HermesInteractionStore —— 失效与裁剪', () => {
  test('超过 staleMs 没续期就读不到，续期后恢复', () => {
    const { instance, advance } = store({ staleMs: 1_000 });
    const lease = instance.issueLease();
    instance.publish({ lease, epoch: 'e1', revision: 1, snapshot: snapshot(1) });
    advance(1_500);
    assert.equal(instance.read().available, false);
    instance.publish({ lease, epoch: 'e1', revision: 1, snapshot: snapshot(1) }); // 同版本 = 续期
    advance(10);
    assert.equal(instance.read().available, true);
  });

  test('默认失联阈值在 15–30 秒之间', () => {
    assert.ok(DEFAULT_STALE_MS >= 15_000 && DEFAULT_STALE_MS <= 30_000);
  });

  test('超过 64 条请求：截断并显式标记', () => {
    const { instance } = store();
    const lease = instance.issueLease();
    const requests = Array.from({ length: 70 }, (_, index) => ({
      bridge_epoch: 'abcd1234ef56',
      profile_id: 'p',
      session_id: `s${index}`,
      request_id: `r${index}`,
      kind: 'clarify',
      status: 'waiting',
      created: index,
      active: false,
      title: 't',
      revision: 1,
    }));
    instance.publish({ lease, epoch: 'e1', revision: 1, snapshot: snapshot(1, { requests }) });
    const read = instance.read();
    assert.equal(read.snapshot?.requests.length, 64);
    assert.equal(read.snapshot?.truncated, true);
  });

  test('clear 之后立刻不可用', () => {
    const { instance } = store();
    const lease = instance.issueLease();
    instance.publish({ lease, epoch: 'e1', revision: 1, snapshot: snapshot(1) });
    instance.clear();
    assert.equal(instance.read().available, false);
  });
});
