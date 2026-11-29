/** 桌宠 Hermes 面板点击契约：旧快照不得发送，宿主拒收不得冒充作答成功。 */
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { test } from 'node:test';
import { runInNewContext } from 'node:vm';
import { groupHermesMenuItems } from '../shared/menu/tree.ts';

function fixture(delivered = true) {
  class PetSprite {}
  const sent: unknown[] = [];
  const script = readFileSync(new URL('../../runtime/electron-helper/sprite/hermes-inbox.js', import.meta.url), 'utf8');
  runInNewContext(script, {
    PetSprite,
    S: { groupHermesMenuItems },
    BASE: 'http://localhost:3082/dsh-pet-7340',
    fetch: async (_url: string, init: { body: string }) => {
      sent.push(JSON.parse(init.body));
      return { ok: true, json: async () => ({ ok: true, delivered }) };
    },
  });
  const item = { owner: 'Hermes 提问·7', label: 'Vue' };
  const sprite = Object.assign(new PetSprite(), {
    pet: { id: 'main' },
    menuItems: [item],
    hermesMenuRevision: 1,
    hermesStateAvailable: true,
    hermesPendingRevision: null,
    hermesInboxStatus: '',
    refreshHermesInbox() {},
  }) as unknown as {
    hermesMenuRevision: number;
    hermesStateAvailable: boolean;
    hermesPendingRevision: number | null;
    hermesInboxStatus: string;
    submitHermesMenuItem(item: { owner: string; label: string }, revision: number): Promise<boolean>;
  };
  return { sprite, item, sent };
}

test('当前选项仅发送一次，保留 owner、label、pet', async () => {
  const { sprite, item, sent } = fixture();
  assert.equal(await sprite.submitHermesMenuItem(item, 1), true);
  assert.equal(await sprite.submitHermesMenuItem(item, 1), false);
  assert.deepEqual(sent, [{ owner: 'Hermes 提问·7', label: 'Vue', pet: 'main' }]);
});

test('旧快照和断线时禁止发送', async () => {
  const { sprite, item, sent } = fixture();
  sprite.hermesMenuRevision = 2;
  assert.equal(await sprite.submitHermesMenuItem(item, 1), false);
  sprite.hermesStateAvailable = false;
  assert.equal(await sprite.submitHermesMenuItem(item, 2), false);
  assert.deepEqual(sent, []);
});

test('宿主未接收点击时不标记成功', async () => {
  const { sprite, item, sent } = fixture(false);
  assert.equal(await sprite.submitHermesMenuItem(item, 1), false);
  assert.equal(sprite.hermesPendingRevision, null);
  assert.equal(sent.length, 1);
});
