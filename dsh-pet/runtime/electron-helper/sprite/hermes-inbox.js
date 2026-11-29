/**
 * Hermes 交互中心面板（原「提问中心」）。
 *
 * 两条数据通道并存，按可用性自动降级：
 * 1. 结构化通道 —— `GET /hermes/snapshot` 拿完整会话/请求/题面，`POST /hermes/action` 提交
 *    `answer` / `focus` / `pin` / `unpin`。刷新由 `/state` 的 `sections.hermesInteraction`
 *    叶子驱动（宿主只在内容变化时升 revision），不额外起轮询器。
 * 2. 菜单通道 —— 老宿主没有快照端点时退回原来的 owner+label 快照，走 `/menu/click`。
 *
 * 语义边界写死在这里：`accepted` 只代表「桌宠发了、宿主收下了」，能不能说「Hermes 已提交」
 * 只看回执（`receiptStage`），绝不把 HTTP 成功当成已作答。
 * @module dsh-pet/runtime/electron-helper/sprite-hermes-inbox
 */
'use strict';

/**
 * 快照「新鲜」阈值：桥每 5s 续一次心跳，丢两拍就当通道断了。
 * 面板据此判断「还能不能答」——宿主的 30s 租约过期只决定快照还能不能读。
 */
const HERMES_FRESH_MS = 10_000;

Object.assign(PetSprite.prototype, {
  hermesMenuGroups() {
    return typeof S.groupHermesMenuItems === 'function'
      ? S.groupHermesMenuItems(this.menuItems)
      : { active: [], inbox: [] };
  },

  setHermesMenuItems(items) {
    this.menuItems = items;
    this.hermesMenuRevision += 1;
    this.hermesPendingRevision = null;
    this.hermesInboxStatus = '';
    this.refreshHermesInbox();
  },

  setHermesStateAvailable(available) {
    if (this.hermesStateAvailable === available) return;
    this.hermesStateAvailable = available;
    this.refreshHermesInbox();
  },

  /**
   * `/state` 的 `sections.hermesInteraction` 叶子到达：它只是「变了，去拉一次」的信号，
   * 真正内容在快照接口里（题面不入公开状态）。面板关着就啥也不做，别白拉。
   */
  onHermesInteractionSignal(leaf) {
    const data = leaf && leaf.data;
    if (!data || typeof data !== 'object') return;
    const revision = typeof data.revision === 'number' ? data.revision : null;
    if (revision !== null && this.hermesSnapshot && revision === this.hermesSnapshot.revision) return;
    if (!this.hermesInboxPanel) return;
    void this.loadHermesSnapshot();
  },

  /** 拉一次快照。失败一律当「没有结构化通道」，退回菜单模式，并把原因写在状态行。 */
  async loadHermesSnapshot() {
    if (this.hermesSnapshotLoading) return this.hermesSnapshotLoading;
    this.hermesSnapshotLoading = (async () => {
      try {
        const response = await fetch(BASE + '/hermes/snapshot', {
          cache: 'no-store',
          headers: { accept: 'application/json' },
        });
        const data = response.ok ? await response.json() : null;
        if (data && data.available === true && data.snapshot) {
          // 快照能读不等于桥还活着：心跳两拍没续上就别让用户对着旧题点。
          const age = typeof data.age_ms === 'number' ? data.age_ms : 0;
          if (age > HERMES_FRESH_MS) {
            this.hermesSnapshot = null;
            this.hermesSnapshotError = '快照已过期，Hermes 心跳中断';
          } else {
            this.hermesSnapshot = data.snapshot;
            this.hermesSnapshotError = '';
          }
        } else {
          this.hermesSnapshot = null;
          this.hermesSnapshotError = data && data.message ? String(data.message) : '快照不可用';
        }
      } catch {
        this.hermesSnapshot = null;
        this.hermesSnapshotError = '快照请求失败';
      } finally {
        this.hermesSnapshotLoading = null;
      }
      if (this.hermesInboxPanel) this.refreshHermesInbox();
      return this.hermesSnapshot;
    })();
    return this.hermesSnapshotLoading;
  },

  toggleHermesInbox() {
    if (this.hermesInboxPanel) {
      this.closeHermesInbox();
      return;
    }
    this.stopThrow();
    this.stopMove();
    this.closeTodo();
    if (this.chatMount) this.chatMount.close();
    const panel = document.createElement('section');
    panel.className = 'dsh-pet-hermes-inbox';
    panel.setAttribute('role', 'dialog');
    panel.setAttribute('aria-label', 'Hermes 交互中心');
    this.hermesInboxPanel = panel;
    this.hermesStage = '';
    document.body.appendChild(panel);
    this.refreshHermesInbox();
    void this.loadHermesSnapshot();
    this.syncInputBusy();
    this.setInteractive(true);
  },

  closeHermesInbox() {
    if (!this.hermesInboxPanel) return;
    this.hermesInboxPanel.remove();
    this.hermesInboxPanel = null;
    this.syncInputBusy();
    if (!this.inputBusy()) this.setInteractive(false);
  },

  refreshHermesInbox() {
    const panel = this.hermesInboxPanel;
    if (!panel) return;

    const title = document.createElement('header');
    const heading = document.createElement('strong');
    heading.textContent = 'Hermes 交互中心';
    const close = document.createElement('button');
    close.type = 'button';
    close.textContent = '关闭';
    close.addEventListener('click', () => this.closeHermesInbox());
    title.append(heading, close);

    const summary = document.createElement('p');
    summary.className = 'dsh-pet-hermes-summary';
    const body = document.createElement('div');

    if (!this.hermesStateAvailable) {
      summary.textContent = '连接不可用，暂时不能回答。';
    } else if (this.hermesSnapshot) {
      summary.textContent = S.snapshotSummary(this.hermesSnapshot) + (this.hermesSnapshotLoading ? ' · 同步中' : '');
      this.renderInteractionCenter(body);
    } else {
      summary.textContent = this.hermesSnapshotLoading
        ? '正在读取交互状态…'
        : '结构化通道不可用（' + (this.hermesSnapshotError || '未知原因') + '），已退回菜单模式。';
      this.renderHermesMenuFallback(body);
    }

    const stage = document.createElement('p');
    stage.className = 'dsh-pet-hermes-stage';
    stage.setAttribute('role', 'status');
    stage.textContent = this.hermesInboxStatus || this.hermesStage || '';

    panel.replaceChildren(title, summary, body, stage);
    const clamp = this.visibleClampRect() || { x: 0, y: 0, w: window.innerWidth, h: window.innerHeight };
    const width = Math.max(0, Math.min(340, clamp.w - 12));
    panel.style.width = width + 'px';
    panel.style.maxHeight = Math.max(0, Math.min(420, clamp.h - 12)) + 'px';
    const hit = this.hit.getBoundingClientRect();
    const preferred = hit.right + 8 + width <= clamp.x + clamp.w ? hit.right + 8 : hit.left - width - 8;
    panel.style.left = Math.max(clamp.x + 6, Math.min(preferred, clamp.x + clamp.w - width - 6)) + 'px';
    panel.style.top = Math.max(clamp.y + 6, Math.min(hit.top, clamp.y + clamp.h - panel.offsetHeight - 6)) + 'px';
    this.syncInputRegions();
  },

  /** 结构化视图：当前请求 → 待处理 → 会话管理。 */
  renderInteractionCenter(body) {
    const snapshot = this.hermesSnapshot;
    const busy = this.hermesPending !== null && this.hermesPending !== undefined;
    const disabled = busy || !this.hermesStateAvailable;

    const section = (label) => {
      const heading = document.createElement('h3');
      heading.textContent = label;
      body.appendChild(heading);
    };

    const active = S.pickActiveRequest(snapshot);
    if (active) {
      const question = active.question;
      section('当前请求 · ' + active.title);
      const meta = document.createElement('p');
      meta.className = 'dsh-pet-hermes-meta';
      meta.textContent = question
        ? '第 ' + question.index + '/' + question.total + ' 题 · ' + question.text
        : '这道题只能在 Hermes 原生界面回答。';
      body.appendChild(meta);
      if (question && question.open_ended) {
        // 开放式问题：渲染输入框，答案以自由文本回传。
        const form = document.createElement('form');
        form.className = 'dsh-pet-hermes-text';
        form.addEventListener('submit', (event) => {
          event.preventDefault();
          void this.submitHermesText(active, input.value, snapshot.revision);
        });
        const input = document.createElement('input');
        input.type = 'text';
        input.className = 'dsh-pet-hermes-text-input';
        input.placeholder = '输入你的回答，回车提交';
        input.disabled = disabled;
        const button = document.createElement('button');
        button.type = 'submit';
        button.textContent = '提交';
        button.disabled = disabled;
        form.append(input, button);
        body.appendChild(form);
      } else if (question) {
        for (const option of question.options) {
          const button = document.createElement('button');
          button.type = 'button';
          button.className = 'dsh-pet-hermes-option';
          button.textContent = option.label;
          button.disabled = disabled;
          button.addEventListener('click', () => void this.submitHermesAnswer(active, option, snapshot.revision));
          body.appendChild(button);
        }
      } else {
        const button = document.createElement('button');
        button.type = 'button';
        button.textContent = '切到这道题';
        button.disabled = disabled;
        button.addEventListener('click', () => void this.submitHermesFocus(active, snapshot.revision));
        body.appendChild(button);
      }
    } else {
      section('当前请求');
      const empty = document.createElement('p');
      empty.textContent = '没有需要现在回答的问题。';
      body.appendChild(empty);
    }

    const pending = S.pendingRequests(snapshot);
    if (pending.length) {
      section('待处理请求');
      for (const request of pending) {
        const row = document.createElement('button');
        row.type = 'button';
        row.className = 'dsh-pet-hermes-request';
        row.textContent = request.title + (request.status === 'submitting' ? ' · 正在提交' : ' · 等待回答');
        row.disabled = disabled;
        row.addEventListener('click', () => void this.submitHermesFocus(request, snapshot.revision));
        body.appendChild(row);
      }
    }

    const rows = S.sessionRows(snapshot);
    if (rows.length) {
      section('会话管理');
      for (const row of rows) {
        const line = document.createElement('div');
        line.className = 'dsh-pet-hermes-session';
        const dot = document.createElement('span');
        dot.className = 'dsh-pet-hermes-dot is-' + row.status;
        const name = document.createElement('span');
        name.className = 'dsh-pet-hermes-session-name';
        name.textContent = row.title;
        const status = document.createElement('span');
        status.className = 'dsh-pet-hermes-session-status';
        status.textContent =
          row.pending_count > 1 ? row.status_label + ' · ' + row.pending_count + ' 条' : row.status_label;
        const pin = document.createElement('button');
        pin.type = 'button';
        pin.className = 'dsh-pet-hermes-pin';
        pin.textContent = row.pinned ? '📌' : '☆';
        pin.title = row.pinned ? '取消固定这个会话' : '固定这个会话（打平时优先）';
        pin.setAttribute('aria-pressed', row.pinned ? 'true' : 'false');
        pin.disabled = disabled;
        pin.addEventListener(
          'click',
          () => void this.submitHermesPin(row, row.pinned ? 'unpin' : 'pin', snapshot.revision),
        );
        line.append(dot, name, status, pin);
        body.appendChild(line);
      }
    }
  },

  /** 老宿主 / 拿不到快照时退回菜单模式（行为与改造前一致）。 */
  renderHermesMenuFallback(body) {
    const groups = this.hermesMenuGroups();
    const owners = new Set(groups.active.map((item) => item.owner));
    const consistent = owners.size <= 1;
    const revision = this.hermesMenuRevision;
    const disabled = !this.hermesStateAvailable || this.hermesPendingRevision === revision || !consistent;
    const appendGroup = (label, items) => {
      if (!items.length) return;
      const name = document.createElement('h3');
      name.textContent = label;
      body.appendChild(name);
      for (const item of items) {
        const button = document.createElement('button');
        button.type = 'button';
        button.textContent = item.label;
        button.disabled = disabled;
        button.addEventListener('click', () => void this.submitHermesMenuItem(item, revision));
        body.appendChild(button);
      }
    };
    if (!consistent) {
      const note = document.createElement('p');
      note.textContent = '请求正在同步，请稍候。';
      body.appendChild(note);
      return;
    }
    appendGroup('当前选项（题面见桌宠气泡）', groups.active);
    appendGroup('其他待处理会话', groups.inbox);
    if (!groups.active.length && !groups.inbox.length) {
      const empty = document.createElement('p');
      empty.textContent = '暂无可在桌宠处理的请求。';
      body.appendChild(empty);
    }
  },

  hermesActionId(prefix) {
    this.hermesActionSeq = (this.hermesActionSeq || 0) + 1;
    return S.nextActionId(prefix, Date.now(), Math.random() + this.hermesActionSeq / 100000);
  },

  /** 统一提交入口：拿结论 → 落话术 → 重拉快照。返回值只表示「宿主收下了」。 */
  async postHermesAction(payload, revision) {
    this.hermesPending = payload.kind;
    this.hermesInboxStatus = '正在发送…';
    this.hermesStage = '';
    this.refreshHermesInbox();
    // 发之前先确认通道还活着：心跳断了两拍就不发，别把回答塞进没人消费的队列里干等回执。
    const fresh = await this.loadHermesSnapshot();
    if (!fresh) {
      this.hermesPending = null;
      this.hermesInboxStatus = '';
      this.hermesStage = '连接不可用，这次回答没有送出去。';
      this.hermesStageAction = payload && payload.action_id ? payload.action_id : '';
      this.refreshHermesInbox();
      return false;
    }
    let outcome = null;
    let message = '';
    try {
      const response = await fetch(BASE + '/hermes/action', {
        method: 'POST',
        headers: { 'content-type': 'application/json', accept: 'application/json' },
        body: JSON.stringify(payload),
      });
      const data = response.ok ? await response.json() : null;
      outcome = data && typeof data.outcome === 'string' ? data.outcome : null;
      message = data && typeof data.message === 'string' ? data.message : '';
    } catch {
      outcome = null; // 传输失败：不知道宿主收没收到，别猜
    }
    this.hermesPending = null;
    if (revision === (this.hermesSnapshot && this.hermesSnapshot.revision)) {
      this.hermesStage = S.actionStage(outcome, message);
      this.hermesInboxStatus = '';
    } else {
      this.hermesStage = '状态已经变化，以最新快照为准。';
      this.hermesInboxStatus = '';
    }
    this.hermesStageAction = payload && payload.action_id ? payload.action_id : '';
    this.refreshHermesInbox();
    void this.loadHermesSnapshot();
    if (outcome === 'accepted' || outcome === 'duplicate') void this.watchHermesReceipt(payload.action_id);
    return outcome === 'accepted' || outcome === 'duplicate';
  },

  /**
   * 回执跟踪：点击被宿主收下之后，按固定间隔查几次 `/hermes/action-receipts`，查到这个 action_id
   * 就把话术换成真结论（「Hermes 已提交」/「已处理完」/「没接受」）。
   *
   * 有界、只在点过一次之后跑、只认自己那一枚 action_id：不新增常驻轮询器，也不拿别人的回执充当
   * 这次的结果；查不到就保留「等 Hermes 确认」，绝不自己编一个成功。
   */
  async watchHermesReceipt(actionId, attempts, intervalMs) {
    if (!actionId) return false;
    const rounds = typeof attempts === 'number' ? attempts : 6;
    const wait =
      typeof intervalMs === 'number'
        ? intervalMs
        : typeof this.hermesReceiptIntervalMs === 'number'
          ? this.hermesReceiptIntervalMs
          : 1500;
    for (let i = 0; i < rounds; i += 1) {
      await new Promise((resolve) => setTimeout(resolve, wait));
      if (!this.hermesInboxPanel) return false;
      let receipt = null;
      try {
        const response = await fetch(BASE + '/hermes/action-receipts', {
          cache: 'no-store',
          headers: { accept: 'application/json' },
        });
        const data = response.ok ? await response.json() : null;
        const list = data && Array.isArray(data.receipts) ? data.receipts : [];
        receipt = list.find((entry) => entry && entry.action_id === actionId) || null;
      } catch {
        return false; // 传输失败：保留现有话术，不猜结果
      }
      if (!receipt) continue;
      // 期间又点过别的动作：这条旧回执不得覆盖新动作的话术。
      if (this.hermesStageAction && this.hermesStageAction !== actionId) return false;
      this.hermesStage = S.receiptStage(receipt.status);
      this.refreshHermesInbox();
      return true;
    }
    // 查满次数还没有回执：桥可能已经不在了。别继续挂着「等确认」，说清楚现在只能去看状态。
    if (this.hermesStageAction === actionId) {
      this.hermesStage = '还没等到 Hermes 确认，请查看最新状态。';
      this.refreshHermesInbox();
    }
    return false;
  },

  async submitHermesAnswer(request, option, revision) {
    const snapshot = this.hermesSnapshot;
    if (!snapshot || !this.hermesStateAvailable) return false;
    const payload = S.buildAnswerAction(snapshot, request, option.option_id, this.hermesActionId('pet-answer'));
    if (!payload) {
      this.hermesStage = '这道题的状态已经变了，请等下一次同步。';
      this.refreshHermesInbox();
      return false;
    }
    return this.postHermesAction(payload, revision);
  },

  /** 开放式问题的自由文本：组装 answer_text 动作，与选项作答走同一条回执路径。 */
  async submitHermesText(request, text, revision) {
    const snapshot = this.hermesSnapshot;
    if (!snapshot || !this.hermesStateAvailable) return false;
    const payload = S.buildAnswerTextAction(snapshot, request, text, this.hermesActionId('pet-answer-text'));
    if (!payload) {
      this.hermesStage = '这道题的状态已经变了，或输入为空，请等下一次同步。';
      this.refreshHermesInbox();
      return false;
    }
    return this.postHermesAction(payload, revision);
  },

  async submitHermesFocus(request, revision) {
    const snapshot = this.hermesSnapshot;
    if (!snapshot || !this.hermesStateAvailable) return false;
    return this.postHermesAction(
      {
        action_id: this.hermesActionId('pet-focus'),
        bridge_epoch: snapshot.bridge_epoch,
        revision: snapshot.revision,
        profile_id: request.profile_id,
        session_id: request.session_id,
        kind: 'focus',
        request_id: request.request_id,
      },
      revision,
    );
  },

  async submitHermesPin(row, kind, revision) {
    const snapshot = this.hermesSnapshot;
    if (!snapshot || !this.hermesStateAvailable) return false;
    return this.postHermesAction(S.buildPinAction(snapshot, row, kind, this.hermesActionId('pet-pin')), revision);
  },

  /** 老通道：owner+label 点击。definitely 只发一次，旧快照不许发。 */
  async submitHermesMenuItem(item, revision) {
    if (!this.hermesStateAvailable || revision !== this.hermesMenuRevision || this.hermesPendingRevision === revision) {
      return false;
    }
    const groups =
      typeof S.groupHermesMenuItems === 'function' ? S.groupHermesMenuItems(this.menuItems) : { active: [], inbox: [] };
    if (new Set(groups.active.map((entry) => entry.owner)).size > 1) return false;
    if (
      ![...groups.active, ...groups.inbox].some((entry) => entry.owner === item.owner && entry.label === item.label)
    ) {
      return false;
    }
    this.hermesPendingRevision = revision;
    this.hermesInboxStatus = '正在发送…';
    this.refreshHermesInbox();
    try {
      const response = await fetch(BASE + '/menu/click', {
        method: 'POST',
        headers: { 'content-type': 'application/json' },
        body: JSON.stringify({ owner: item.owner, label: item.label, pet: this.pet.id }),
      });
      const data = response.ok ? await response.json() : null;
      const delivered = data?.ok === true && data?.delivered === true;
      if (revision === this.hermesMenuRevision) {
        if (!delivered) this.hermesPendingRevision = null;
        this.hermesInboxStatus = delivered ? '已发送，等待 Hermes 确认。' : '请求已变化或未接收，请查看最新状态。';
        this.refreshHermesInbox();
      }
      return delivered;
    } catch {
      // 传输失败时不能确定宿主是否已经收到，保持本次点击禁用，等待新快照。
      if (revision === this.hermesMenuRevision) {
        this.hermesInboxStatus = '发送结果未知，请等待同步或在 Hermes 界面查看。';
        this.refreshHermesInbox();
      }
      return false;
    }
  },
});
