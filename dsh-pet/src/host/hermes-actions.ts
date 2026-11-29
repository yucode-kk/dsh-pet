/**
 * 桌宠 / 面板交上来的结构化操作：一个小的内存邮箱 + 回执。
 *
 * 语义边界（重要）：
 * - `POST /hermes/action` 的 `accepted` 只表示**宿主收下了**，不表示 Hermes 已经作答；
 * - 只有 Python 桥按完整身份核对后调用真正的 resolver，才产生 `submitted`；
 * - 原生界面先答、或请求被判 stale，回执只能是 `rejected` / `unknown`，绝不重投。
 *
 * 因此这里做三件事：校验形状、按 `action_id` 幂等、按租约把动作交给唯一的消费者。
 * @module dsh-pet/src/host/hermes-actions
 */
import type { HermesInteractionStore } from './hermes-interaction.ts';

/** 允许的操作种类。命令、密码一律不在协议里；开放式 clarify 的文本走 ``answer`` 的 ``answer_text`` 字段。 */
export const ACTION_KINDS = ['answer', 'focus', 'pin', 'unpin'] as const;
export type ActionKind = (typeof ACTION_KINDS)[number];

/** 桌宠 / 面板交上来的原始动作。 */
export interface ActionInput {
  action_id: string;
  bridge_epoch: string;
  revision: number;
  profile_id: string;
  session_id: string;
  kind: ActionKind;
  request_id?: string;
  question_id?: string;
  option_id?: string;
  /** 开放式 clarify 的自由文本答案（有选项的题不用这个字段）。 */
  answer_text?: string;
}

/** 宿主对一次提交的即时结论（不代表结算）。 */
export type ActionOutcome = 'accepted' | 'duplicate' | 'stale' | 'rejected' | 'unavailable';

/** 邮箱里排队的一条动作。 */
export interface QueuedAction extends ActionInput {
  received: number;
}

/** 执行回执：由 Python 桥回传，挂在下一版快照里。 */
export type ReceiptStatus = 'submitted' | 'resolved' | 'rejected' | 'unknown';
export interface ActionReceipt {
  action_id: string;
  status: ReceiptStatus;
  at: number;
  detail?: string;
}

export interface MailboxOptions {
  store: HermesInteractionStore;
  /** 队列上限：满了返回 busy，不静默丢。 */
  capacity?: number;
  /** 回执上限（只留最近的）。 */
  receipts?: number;
  /** 快照「新鲜」阈值：桥每 5s 续一次心跳，丢两拍照旧收动作等于把回答丢进没人消费的队列。 */
  freshMs?: number;
  now?: () => number;
}

/** 默认新鲜阈值：两拍心跳。比 {@link DEFAULT_STALE_MS} 严得多——过期只该决定「还能不能答」。 */
export const DEFAULT_FRESH_MS = 10_000;

const ID_MAX = 96;

/** 只认这四种，字段按种类区分必填。 */
function shapeError(input: ActionInput): string | null {
  const id = String(input.action_id ?? '').trim();
  if (!id || id.length > ID_MAX) return 'action_id';
  if (!ACTION_KINDS.includes(input.kind)) return 'kind';
  if (!String(input.bridge_epoch ?? '').trim()) return 'bridge_epoch';
  if (!Number.isInteger(input.revision) || input.revision < 0) return 'revision';
  if (!String(input.profile_id ?? '').trim()) return 'profile_id';
  if (!String(input.session_id ?? '').trim()) return 'session_id';
  if (input.kind === 'answer') {
    if (!String(input.request_id ?? '').trim()) return 'request_id';
    if (!String(input.question_id ?? '').trim()) return 'question_id';
    // 自由文本与选项二选一：开放式题走 answer_text，有选项的题走 option_id。
    if (String(input.answer_text ?? '').trim()) return null;
    if (!String(input.option_id ?? '').trim()) return 'option_id';
  }
  if (input.kind === 'focus' && !String(input.request_id ?? '').trim()) return 'request_id';
  return null;
}

/** 有界 FIFO + 幂等 + 回执。 */
export class HermesActionMailbox {
  declare private readonly store: HermesInteractionStore;
  declare private readonly capacity: number;
  declare private readonly receiptLimit: number;
  declare private readonly freshMs: number;
  declare private readonly now: () => number;
  declare private queue: QueuedAction[];
  declare private seen: Map<string, number>;
  declare private receiptsList: ActionReceipt[];

  constructor(options: MailboxOptions) {
    this.store = options.store;
    this.capacity = options.capacity ?? 64;
    this.receiptLimit = options.receipts ?? 128;
    this.freshMs = options.freshMs ?? DEFAULT_FRESH_MS;
    this.now = options.now ?? Date.now;
    // 类字段一律「declare + 构造器赋值」：字段声明会被 tsdown 编译成
    // @oxc-project/runtime/helpers/defineProperty 的运行时依赖，prepack-check 会拦下。
    this.queue = [];
    this.seen = new Map();
    this.receiptsList = [];
  }

  /** 提交一条动作。`accepted` 仅代表宿主收下了。 */
  submit(input: ActionInput): { outcome: ActionOutcome; message?: string } {
    const bad = shapeError(input);
    if (bad) return { outcome: 'rejected', message: `bad-${bad}` };

    const id = input.action_id.trim();
    if (this.seen.has(id)) return { outcome: 'duplicate' };

    // 快照过期 / epoch 不符：面板拿着旧界面在点，不能当有效操作
    const read = this.store.read();
    if (!read.available || !read.snapshot) return { outcome: 'unavailable', message: 'bridge-down' };
    // 心跳断了（Gateway 挂了）：桥已经不在了，收下动作只会让它烂在无人消费的队列里，
    // 面板等不到回执也等不到失败，只能干等。这里直接说不行。
    if (read.ageMs > this.freshMs) return { outcome: 'unavailable', message: 'bridge-stale' };
    if (read.snapshot.bridge_epoch !== input.bridge_epoch) {
      return { outcome: 'stale', message: 'bridge-epoch' };
    }
    if (input.revision > read.revision) return { outcome: 'stale', message: 'revision-ahead' };
    if (read.revision - input.revision > 1) return { outcome: 'stale', message: 'revision-lag' };

    // 请求是不是还在这一版里（answer 必须指向当前存在的 request）
    if (input.kind === 'answer') {
      const request = read.snapshot.requests.find((entry) => entry.request_id === input.request_id);
      if (!request) return { outcome: 'stale', message: 'request-gone' };
      if (request.status === 'native_only') return { outcome: 'rejected', message: 'native-only' };
      if (request.question && request.question.question_id !== input.question_id) {
        return { outcome: 'stale', message: 'question-moved' }; // 上一题的点击不能答下一题
      }
    }

    if (this.queue.length >= this.capacity) return { outcome: 'rejected', message: 'busy' };

    this.seen.set(id, this.now());
    if (this.seen.size > this.capacity * 8) {
      // 幂等表有界：老的丢掉，宁可重复也不无限涨
      const cutoff = [...this.seen.entries()].sort((left, right) => left[1] - right[1]);
      for (const [key] of cutoff.slice(0, cutoff.length - this.capacity * 4)) this.seen.delete(key);
    }
    this.queue.push({ ...input, action_id: id, received: this.now() });
    return { outcome: 'accepted' };
  }

  /** 唯一消费者取走全部待办（只有当前租约持有人可以拿）。 */
  take(lease?: string): { ok: boolean; actions: QueuedAction[]; dropped: number; reason?: string } {
    // 带租约调用时必须对上当前那枚：换进程之后老消费者取不到任何东西。
    const alive = lease ? this.store.leaseMatches(lease) : this.store.leaseAlive();
    if (!alive) return { ok: false, actions: [], dropped: 0, reason: 'no-lease' };
    const actions = this.queue;
    this.queue = [];
    return { ok: true, actions, dropped: 0 };
  }

  /** 排队条数（面板显示「宿主已接收，等待 Hermes」用）。 */
  get pending(): number {
    return this.queue.length;
  }

  /** 记一批回执（有界，只留最近）。 */
  record(receipts: ActionReceipt[]): number {
    const valid: ActionReceipt[] = [];
    for (const receipt of receipts) {
      if (!receipt || typeof receipt.action_id !== 'string') continue;
      if (!['submitted', 'resolved', 'rejected', 'unknown'].includes(receipt.status)) continue;
      valid.push({ ...receipt, at: Number(receipt.at) || this.now() });
    }
    if (valid.length === 0) return 0;
    this.receiptsList = [...this.receiptsList, ...valid].slice(-this.receiptLimit);
    return valid.length;
  }

  /** 读取回执（Python 桥把执行结果回传后，面板据此更新状态）。 */
  receipts(): ActionReceipt[] {
    return [...this.receiptsList];
  }

  /** 清空（宿主重启 / 测试用）。 */
  clear(): void {
    this.queue = [];
    this.seen.clear();
    this.receiptsList = [];
  }
}
