/**
 * /hermes/* 三个端点的契约测试：领租约、发布、读取，以及公开 /state 只暴露信号叶子的前提
 * （题面只出现在带租约的发布与私有读取里）。
 */
import assert from 'node:assert/strict';
import { describe, test } from 'node:test';

import type { RouteResult } from '../http.ts';
import { HermesActionMailbox } from '../hermes-actions.ts';
import { HermesInteractionStore } from '../hermes-interaction.ts';
import { handleHermesInteractionRoutes } from './hermes-interaction.ts';
import type { PetRouteDeps, RouteInput } from './types.ts';

/** 只关心 JSON 应答：file 应答在这几个端点里不该出现。 */
// eslint-disable-next-line @typescript-eslint/no-explicit-any -- 契约测试只读字段，建模反而是噪声
type JsonBody = any;

function json(res: RouteResult | undefined): { status: number; obj: JsonBody } {
  assert.equal(res?.kind, 'json');
  const narrowed = res as { kind: 'json'; status: number; obj: unknown };
  return { status: narrowed.status, obj: narrowed.obj };
}

function harness() {
  const store = new HermesInteractionStore({ newLease: () => 'lease-fixed' });
  const hermesActions = new HermesActionMailbox({ store });
  const deps = { hermesInteraction: store, hermesActions } as unknown as PetRouteDeps;
  const call = (rest: string, method: string, body?: string) =>
    handleHermesInteractionRoutes(deps, {
      url: new URL(`http://127.0.0.1/dsh-pet-7340/${rest}`),
      rest: rest.split('?')[0], // 真实分发器切掉查询串，这里照做

      method,
      body,
    } as RouteInput);
  return { store, call };
}

function snapshotBody(revision: number) {
  return JSON.stringify({
    lease: 'lease-fixed',
    epoch: 'e1',
    revision,
    snapshot: {
      version: 1,
      bridge_epoch: 'e1',
      revision,
      sessions: [
        {
          profile_id: 'default',
          session_id: 's1',
          title: '项目 A',
          status: 'waiting',
          pending_count: 1,
          last_event_time: 5,
        },
      ],
      requests: [
        {
          bridge_epoch: 'e1',
          profile_id: 'default',
          session_id: 's1',
          request_id: 'r1',
          kind: 'clarify',
          status: 'waiting',
          created: 5,
          active: true,
          title: '项目 A',
          revision,
          question: {
            question_id: 'q0',
            text: '用哪个端口？',
            index: 1,
            total: 1,
            options: [{ option_id: 'o0', label: '3080' }],
          },
        },
      ],
      pending_total: 1,
      truncated: false,
      active_request_id: 'r1',
      pinned_session_id: null,
    },
  });
}

describe('handleHermesInteractionRoutes —— /hermes 三个端点', () => {
  test('POST /hermes/lease 发租约', async () => {
    const { call } = harness();
    const res = json(await call('hermes/lease', 'POST'));
    assert.equal(res.status, 200);
    assert.deepEqual(res.obj, { ok: true, lease: 'lease-fixed' });
  });

  test('没有快照时 GET 明确回 available:false，而不是 404', async () => {
    const { call } = harness();
    const payload = json(await call('hermes/snapshot', 'GET')).obj;
    assert.equal(payload.available, false);
    assert.equal(payload.revision, 0);
  });

  test('POST 发布成功之后 GET 拿得到完整题面', async () => {
    const { call } = harness();
    await call('hermes/lease', 'POST');
    const published = json(await call('hermes/snapshot', 'POST', snapshotBody(1))).obj;
    assert.equal(published.outcome, 'accepted');

    const read = json(await call('hermes/snapshot', 'GET')).obj;
    assert.equal(read.available, true);
    assert.equal(read.snapshot.requests[0].question.text, '用哪个端口？');
    assert.equal(read.snapshot.requests[0].question.options[0].label, '3080');
  });

  test('同一版本重复发布 → duplicate；坏 JSON → 400', async () => {
    const { call } = harness();
    await call('hermes/lease', 'POST');
    await call('hermes/snapshot', 'POST', snapshotBody(2));
    const dup = json(await call('hermes/snapshot', 'POST', snapshotBody(2))).obj;
    assert.equal(dup.outcome, 'duplicate');

    const bad = json(await call('hermes/snapshot', 'POST', '{'));
    assert.equal(bad.status, 400);
  });

  test('方法不对 → 405', async () => {
    const { call } = harness();
    assert.equal(json(await call('hermes/lease', 'GET')).status, 405);
    assert.equal(json(await call('hermes/snapshot', 'DELETE')).status, 405);
  });

  test('结构化动作：收下 → 唯一消费者按租约取走 → 回执可读回', async () => {
    const { call } = harness();
    await call('hermes/lease', 'POST');
    await call('hermes/snapshot', 'POST', snapshotBody(1));

    const submitted = json(
      await call(
        'hermes/action',
        'POST',
        JSON.stringify({
          action_id: 'a1',
          bridge_epoch: 'e1',
          revision: 1,
          profile_id: 'default',
          session_id: 's1',
          kind: 'answer',
          request_id: 'r1',
          question_id: 'q0',
          option_id: 'q0:0',
        }),
      ),
    ).obj;
    assert.equal(submitted.ok, true);
    assert.equal(submitted.outcome, 'accepted');

    const taken = json(await call('hermes/actions?lease=lease-fixed', 'GET')).obj;
    assert.equal(taken.ok, true);
    assert.deepEqual(
      taken.actions.map((action: { action_id: string }) => action.action_id),
      ['a1'],
    );

    // 取走就空了：唯一结算
    const empty = json(await call('hermes/actions?lease=lease-fixed', 'GET')).obj;
    assert.deepEqual(empty.actions, []);

    const saved = json(
      await call(
        'hermes/action-receipts',
        'POST',
        JSON.stringify({ receipts: [{ action_id: 'a1', status: 'submitted', at: 9 }] }),
      ),
    ).obj;
    assert.equal(saved.saved, 1);
    const receipts = json(await call('hermes/action-receipts', 'GET')).obj;
    assert.deepEqual(receipts.receipts, [{ action_id: 'a1', status: 'submitted', at: 9 }]);
  });

  test('没有租约的消费者取不到动作', async () => {
    const { call } = harness();
    await call('hermes/lease', 'POST');
    await call('hermes/snapshot', 'POST', snapshotBody(1));
    const taken = json(await call('hermes/actions?lease=wrong-lease', 'GET')).obj;
    assert.equal(taken.ok, false);
    assert.equal(taken.reason, 'no-lease');
  });

  test('动作端点：坏 JSON → 400，方法不对 → 405', async () => {
    const { call } = harness();
    assert.equal(json(await call('hermes/action', 'POST', '{')).status, 400);
    assert.equal(json(await call('hermes/action', 'GET')).status, 405);
    assert.equal(json(await call('hermes/action-receipts', 'POST', '{}')).status, 400);
  });

  test('非 hermes 路径不接管', async () => {
    const { call } = harness();
    assert.equal(await call('menu/item', 'POST', '{}'), undefined);
  });
});
