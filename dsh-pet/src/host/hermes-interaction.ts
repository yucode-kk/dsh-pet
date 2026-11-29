/**
 * Hermes Interaction 快照的宿主侧内存投影。
 *
 * 只存「最近一次被接收的快照」和它的租约/代次/版本，不落盘、不排队：
 * 生产者（Hermes 插件的 Python 桥）拿宿主发的租约发布，消费端（Electron 面板）
 * 读当前快照。判定集中在 {@link HermesInteractionStore.publish} 一处，路由只转发结论。
 *
 * 必须始终成立：
 *  - 没有租约、租约过期、版本倒退的上报一律不覆盖已有快照；
 *  - 超时未续期的快照读出来是 `available:false`，绝不把陈旧的等待中请求当成还能作答；
 *  - 这一层不解释题面，只搬运已归一化的快照。
 * @module dsh-pet/src/host/hermes-interaction
 */
import type { InteractionSnapshot } from '../shared/hermes-interaction.ts';
import { normalizeSnapshot } from '../shared/hermes-interaction.ts';

/** 上报结论：只有 `accepted` 改了快照，其余都是「没生效」。 */
export type PublishOutcome = 'accepted' | 'duplicate' | 'stale' | 'rejected';

/** 一次上报的输入。 */
export interface PublishInput {
  /** 宿主发的租约；没带或对不上就不收。 */
  readonly lease: string;
  /** 桥实例的代次；换代次 = 新进程，版本号可以重置。 */
  readonly epoch: string;
  readonly revision: number;
  readonly snapshot: unknown;
}

/** 读快照的结论。 */
export interface SnapshotRead {
  readonly available: boolean;
  readonly revision: number;
  readonly ageMs: number;
  readonly snapshot?: InteractionSnapshot;
}

/** store 的可调参数（测试用它把时间与超时钉死）。 */
export interface StoreOptions {
  /** 时钟，默认 `Date.now`。 */
  readonly now?: () => number;
  /** 多久没续期就当生产者失联，默认 30s。 */
  readonly staleMs?: number;
  /** 快照变化时的回调（用于写 /state 信号叶子）。 */
  readonly onChange?: (available: boolean, revision: number) => void;
  /** 租约随机源，默认 crypto.randomUUID。 */
  readonly newLease?: () => string;
}

interface Held {
  lease: string;
  epoch: string;
  revision: number;
  updatedAt: number;
  snapshot: InteractionSnapshot;
}

/** 快照投影的默认失联阈值：与计划里 15–30s 的续期窗口对齐。 */
export const DEFAULT_STALE_MS = 30_000;

/** 一个租约的寿命上限：超过就不再接受它的上报，避免老进程写回。 */
const LEASE_TTL_MS = 10 * 60 * 1000;

/** 内存投影。 */
export class HermesInteractionStore {
  declare private readonly now: () => number;
  declare private readonly staleMs: number;
  declare private readonly onChange?: (available: boolean, revision: number) => void;
  declare private readonly newLease: () => string;
  declare private held: Held | null;
  /** 当前有效的租约及其签发时间。 */
  declare private lease: { id: string; issuedAt: number } | null;
  /** 最近一次对外可见的 revision（含失效时刻），供 /state 信号叶子去重。 */
  declare private lastPublished: number;

  constructor(options: StoreOptions = {}) {
    this.now = options.now ?? (() => Date.now());
    this.staleMs = options.staleMs ?? DEFAULT_STALE_MS;
    this.onChange = options.onChange;
    this.newLease = options.newLease ?? (() => crypto.randomUUID());
    // 同 hermes-actions.ts：字段初始化器会被 tsdown 编成 @oxc-project/runtime
    // 的 defineProperty 运行时依赖，prepack-check 明确禁止，这里改成构造器赋值。
    this.held = null;
    this.lease = null;
    this.lastPublished = -1;
  }

  /**
   * 签发一枚新租约；旧的立即作废。
   *
   * 桥每次启动（包括 Gateway 重启后重新拉起）都要先领租约，老进程手里的租约自然失效。
   */
  issueLease(): string {
    const id = this.newLease();
    this.lease = { id, issuedAt: this.now() };
    return id;
  }

  /** 当前租约是否仍然有效（过期 / 没发过都不算）。 */
  leaseAlive(): boolean {
    if (!this.lease) return false;
    return this.now() - this.lease.issuedAt <= LEASE_TTL_MS;
  }

  /** 这枚租约是不是当前生效的那一枚（消费者取动作时用来认人）。 */
  leaseMatches(id: string): boolean {
    if (!this.lease || !id) return false;
    return this.lease.id === id && this.leaseAlive();
  }

  /** 上报一份快照，返回是否真的生效。 */
  publish(input: PublishInput): { outcome: PublishOutcome; revision: number; message?: string } {
    const revision = this.held?.revision ?? 0;
    if (!input || typeof input.lease !== 'string' || !input.lease) {
      return { outcome: 'rejected', revision, message: '缺少租约' };
    }
    if (!this.lease || input.lease !== this.lease.id) {
      return { outcome: 'stale', revision, message: '租约已失效，重新领一枚' };
    }
    if (!this.leaseAlive()) {
      this.lease = null;
      return { outcome: 'stale', revision, message: '租约过期，重新领一枚' };
    }
    const normalized = normalizeSnapshot(input.snapshot);
    if (!normalized.ok) {
      return { outcome: 'rejected', revision, message: normalized.message };
    }
    const epoch = typeof input.epoch === 'string' ? input.epoch : normalized.snapshot.bridge_epoch;
    const nextRevision = Math.max(0, Math.floor(input.revision));
    if (this.held) {
      if (this.held.epoch === epoch) {
        if (nextRevision === this.held.revision) {
          this.held.updatedAt = this.now(); // 续期：同版本重复上报只刷新存活时间
          return { outcome: 'duplicate', revision: this.held.revision };
        }
        if (nextRevision < this.held.revision) {
          return { outcome: 'stale', revision: this.held.revision, message: '版本倒退，忽略' };
        }
      }
    }
    this.held = {
      lease: input.lease,
      epoch,
      revision: nextRevision,
      updatedAt: this.now(),
      snapshot: normalized.snapshot,
    };
    this.emit(true);
    return { outcome: 'accepted', revision: nextRevision };
  }

  /** 读当前快照；过期或没有就 `available:false`。 */
  read(): SnapshotRead {
    if (!this.held) return { available: false, revision: 0, ageMs: Infinity };
    const ageMs = this.now() - this.held.updatedAt;
    if (ageMs > this.staleMs) {
      // 不删快照：生产者可能只是暂时卡住，恢复后续期即可；只是不再对外可用。
      this.emit(false);
      return { available: false, revision: this.held.revision, ageMs };
    }
    this.emit(true);
    return { available: true, revision: this.held.revision, ageMs, snapshot: this.held.snapshot };
  }

  /** 生产者退出时主动收工：快照立刻不可用，租约作废。 */
  clear(): void {
    this.held = null;
    this.lease = null;
    this.emit(false);
  }

  /** 只在「可用性 / 版本」真的变了时才回调，避免每次读都写一个叶子。 */
  private emit(available: boolean): void {
    const revision = this.held?.revision ?? 0;
    const key = available ? revision : -1;
    if (key === this.lastPublished) return;
    this.lastPublished = key;
    this.onChange?.(available, revision);
  }
}
