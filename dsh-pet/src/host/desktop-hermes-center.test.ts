/**
 * Interaction Center 面板接线契约：点下去发的必须是这一版快照里的身份，
 * 回来的 accepted 只能说「已发送」，stale / rejected 必须明说作废。
 */
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { test } from 'node:test';
import { runInNewContext } from 'node:vm';
import * as shared from '../shared/hermes-interaction-view.ts';
import type { InteractionSnapshot } from '../shared/hermes-interaction.ts';

const SCRIPT = readFileSync(new URL('../../runtime/electron-helper/sprite/hermes-inbox.js', import.meta.url), 'utf8');

interface Sent {
  url: string;
  body: unknown;
}

function snapshot(overrides: Partial<InteractionSnapshot> = {}): InteractionSnapshot {
  return {
    version: 1,
    bridge_epoch: 'epoch-1',
    revision: 7,
    sessions: [
      {
        profile_id: 'default',
        session_id: 's1',
        title: '项目 A',
        status: 'waiting',
        pending_count: 1,
        last_event_time: 1,
      },
      {
        profile_id: 'default',
        session_id: 's2',
        title: '项目 B',
        status: 'working',
        pending_count: 0,
        last_event_time: 2,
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
        created: 5,
        active: true,
        title: '项目 A',
        revision: 7,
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
      },
    ],
    pending_total: 1,
    truncated: false,
    active_request_id: 'r1',
    pinned_session_id: null,
    pinned_sessions: [],
    ...overrides,
  };
}

function fixture(
  reply: { outcome?: string; message?: string } | 'throw' = {},
  receipts: Array<{ action_id: string; status: string }> = [],
) {
  class PetSprite {}
  const sent: Sent[] = [];
  const asked: string[] = [];
  const snap = snapshot();
  runInNewContext(SCRIPT, {
    PetSprite,
    S: shared,
    setTimeout,
    clearTimeout,
    BASE: 'http://localhost:3082/dsh-pet-7340',
    fetch: async (url: string, init?: { body: string }) => {
      if (/\/hermes\/action-receipts$/.test(url)) {
        asked.push(url);
        return { ok: true, json: async () => ({ ok: true, receipts }) };
      }
      sent.push({ url, body: JSON.parse(String(init && init.body)) });
      if (reply === 'throw') throw new Error('offline');
      return { ok: true, json: async () => ({ ok: true, ...reply }) };
    },
  });
  const sprite = Object.assign(new PetSprite(), {
    pet: { id: 'main' },
    menuItems: [],
    hermesMenuRevision: 1,
    hermesStateAvailable: true,
    hermesPendingRevision: null,
    hermesInboxStatus: '',
    hermesPending: null,
    hermesStage: '',
    hermesActionSeq: 0,
    hermesSnapshot: snap,
    hermesStageAction: '',
    hermesReceiptIntervalMs: 5,
    hermesInboxPanel: {},
    refreshHermesInbox() {},
    // 真实实现会去拉一次快照；这里按「通道健康」直接回当前快照（要测断线就在用例里换掉它）。
    loadHermesSnapshot: () => Promise.resolve(snap),
  }) as unknown as {
    hermesStage: string;
    hermesStageAction: string;
    hermesPending: string | null;
    hermesReceiptIntervalMs: number;
    submitHermesAnswer(request: unknown, option: unknown, revision: number): Promise<boolean>;
    submitHermesPin(row: unknown, kind: 'pin' | 'unpin', revision: number): Promise<boolean>;
    watchHermesReceipt(actionId: string, attempts?: number, intervalMs?: number): Promise<boolean>;
  };
  return { sprite, snap, sent, asked, receipts };
}

test('选项点击发出的是这一版快照的四级身份', async () => {
  const { sprite, snap, sent } = fixture({ outcome: 'accepted' });
  const ok = await sprite.submitHermesAnswer(snap.requests[0], { option_id: 'q0:1', label: 'Vue' }, 7);
  assert.equal(ok, true);
  assert.equal(sent.length, 1);
  assert.match(sent[0].url, /\/hermes\/action$/);
  const body = sent[0].body as Record<string, unknown>;
  assert.equal(body.kind, 'answer');
  assert.equal(body.bridge_epoch, 'epoch-1');
  assert.equal(body.revision, 7);
  assert.equal(body.profile_id, 'default');
  assert.equal(body.session_id, 's1');
  assert.equal(body.request_id, 'r1');
  assert.equal(body.question_id, 'q0');
  assert.equal(body.option_id, 'q0:1');
  assert.match(String(body.action_id), /^pet-answer-/);
});

test('accepted 只说已发送，不说已回答', async () => {
  const { sprite, snap } = fixture({ outcome: 'accepted' });
  await sprite.submitHermesAnswer(snap.requests[0], { option_id: 'q0:0', label: 'React' }, 7);
  assert.match(sprite.hermesStage, /等 Hermes 确认/);
  assert.doesNotMatch(sprite.hermesStage, /已回答|已作答/);
  assert.equal(sprite.hermesPending, null);
});

test('stale 与 rejected 带理由，且不当成功', async () => {
  const stale = fixture({ outcome: 'stale', message: 'question-moved' });
  assert.equal(await stale.sprite.submitHermesAnswer(stale.snap.requests[0], { option_id: 'q0:0' }, 7), false);
  assert.match(stale.sprite.hermesStage, /作废.*question-moved/);

  const rejected = fixture({ outcome: 'rejected', message: 'native-only' });
  assert.equal(await rejected.sprite.submitHermesAnswer(rejected.snap.requests[0], { option_id: 'q0:0' }, 7), false);
  assert.match(rejected.sprite.hermesStage, /没有接受.*native-only/);
});

test('传输失败不猜结果', async () => {
  const { sprite, snap, sent } = fixture('throw');
  assert.equal(await sprite.submitHermesAnswer(snap.requests[0], { option_id: 'q0:0' }, 7), false);
  assert.equal(sent.length, 1); // 请求确实发出去过，只是没拿到回应
  assert.match(sprite.hermesStage, /状态已经变化|未知/);
});

test('快照换了 revision 时不把旧结论贴到新状态上', async () => {
  const { sprite, snap } = fixture({ outcome: 'accepted' });
  await sprite.submitHermesAnswer(snap.requests[0], { option_id: 'q0:0' }, 6);
  assert.match(sprite.hermesStage, /以最新快照为准/);
});

test('选项不在这一版里就不发请求', async () => {
  const { sprite, snap, sent } = fixture({ outcome: 'accepted' });
  assert.equal(await sprite.submitHermesAnswer(snap.requests[0], { option_id: 'q0:9' }, 7), false);
  assert.equal(sent.length, 0);
  assert.match(sprite.hermesStage, /状态已经变了/);
});

test('回执到了才敢说 Hermes 已提交', async () => {
  const { sprite, snap, sent, asked, receipts } = fixture({ outcome: 'accepted' });
  await sprite.submitHermesAnswer(snap.requests[0], { option_id: 'q0:0' }, 7);
  // 宿主只说「收下了」，此刻不许自称已提交
  assert.match(sprite.hermesStage, /等 Hermes 确认/);
  assert.doesNotMatch(sprite.hermesStage, /Hermes 已提交/);

  const actionId = String((sent[0].body as Record<string, unknown>).action_id);
  receipts.push({ action_id: actionId, status: 'submitted' });
  await new Promise((resolve) => setTimeout(resolve, 80));
  assert.ok(asked.length > 0, '应当去查过回执');
  assert.match(sprite.hermesStage, /Hermes 已提交/);
});

test('别的动作的回执不覆盖这条的话术', async () => {
  const { sprite, receipts } = fixture({ outcome: 'accepted' });
  sprite.hermesStage = '已发送，宿主已接收；等 Hermes 确认。';
  sprite.hermesStageAction = 'pet-answer-new';
  receipts.push({ action_id: 'pet-answer-old', status: 'submitted' });
  assert.equal(await sprite.watchHermesReceipt('pet-answer-old', 2, 5), false);
  assert.match(sprite.hermesStage, /等 Hermes 确认/);
});

test('心跳断了就不发：不把回答塞进没人消费的队列', async () => {
  const { sprite, snap, sent } = fixture({ outcome: 'accepted' });
  (sprite as unknown as { loadHermesSnapshot: () => Promise<unknown> }).loadHermesSnapshot = async () => null;
  const ok = await sprite.submitHermesAnswer(snap.requests[0], { option_id: 'q0:0', label: 'React' }, 7);
  assert.equal(ok, false);
  assert.equal(sent.length, 0, '断线时一个动作都不该发出去');
  assert.match(sprite.hermesStage, /连接不可用/);
  assert.equal(sprite.hermesPending, null);
});

test('回执一直不来时不留「等确认」的假挂起', async () => {
  const { sprite } = fixture({ outcome: 'accepted' });
  sprite.hermesStage = '已发送，宿主已接收；等 Hermes 确认。';
  sprite.hermesStageAction = 'pet-answer-x';
  assert.equal(await sprite.watchHermesReceipt('pet-answer-x', 1, 5), false);
  assert.match(sprite.hermesStage, /还没等到 Hermes 确认/);
});

test('图钉钉的是会话，不带 request_id', async () => {
  const { sprite, sent } = fixture({ outcome: 'accepted' });
  const row = { key: 'default|s2', profile_id: 'default', session_id: 's2', pinned: false };
  assert.equal(await sprite.submitHermesPin(row, 'pin', 7), true);
  const body = sent[0].body as Record<string, unknown>;
  assert.equal(body.kind, 'pin');
  assert.equal(body.session_id, 's2');
  assert.equal('request_id' in body, false);
});
