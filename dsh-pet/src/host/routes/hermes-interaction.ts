/**
 * Hermes Interaction 快照端点：领租约、发布、读取。
 *
 * 三个端点都在 `/hermes/` 前缀下，显式排除在「无需令牌的只读路由」之外（见
 * standalone/request-security）：题面和选项只在带进程令牌的请求里出现。
 *
 * 公开的 `/state` 只拿得到 `sections.hermesInteraction = { available, revision }` 这一枚信号叶子，
 * 面板看到 counter 变了再来这里私有拉取——题面永远不进每秒一次的快照。
 * @module dsh-pet/src/host/routes/hermes-interaction
 */
import type { ActionInput, ActionReceipt } from '../hermes-actions.ts';
import type { RouteResult } from '../http.ts';
import { failResult, invalidJson, methodNotAllowed, okResult } from './result.ts';
import type { PetRouteDeps, RouteInput } from './types.ts';

/** 快照领域：未命中返回 undefined，命中返回应答。 */
export async function handleHermesInteractionRoutes(
  deps: PetRouteDeps,
  input: RouteInput,
): Promise<RouteResult | undefined> {
  const { hermesActions, hermesInteraction } = deps;
  const { body, method, rest } = input;

  // 桌宠 / 面板交上来的结构化操作。accepted 只代表「宿主收下了」。
  if (rest === 'hermes/action') {
    if (method !== 'POST') return methodNotAllowed();
    let parsed: unknown;
    try {
      parsed = JSON.parse(body ?? '');
    } catch {
      return invalidJson();
    }
    if (typeof parsed !== 'object' || parsed === null) return invalidJson();
    const result = hermesActions.submit(parsed as ActionInput);
    return okResult({
      ok: result.outcome === 'accepted' || result.outcome === 'duplicate',
      outcome: result.outcome,
      ...(result.message ? { message: result.message } : {}),
    });
  }

  // 回执：Python 桥把「Hermes 已提交 / 已失效」写回来，挂在下一版快照里给面板。
  if (rest === 'hermes/action-receipts') {
    if (method === 'GET') return okResult({ ok: true, receipts: hermesActions.receipts() });
    if (method !== 'POST') return methodNotAllowed();
    let parsed: unknown;
    try {
      parsed = JSON.parse(body ?? '');
    } catch {
      return invalidJson();
    }
    const receipts = (parsed as { receipts?: unknown } | null)?.receipts;
    if (!Array.isArray(receipts)) return invalidJson();
    return okResult({ ok: true, saved: hermesActions.record(receipts as ActionReceipt[]) });
  }

  // 唯一的消费者取走待办（靠租约认人：换进程后老消费者取不到）。
  if (rest === 'hermes/actions') {
    if (method !== 'GET') return methodNotAllowed();
    const taken = hermesActions.take(input.url.searchParams.get('lease') ?? undefined);
    return okResult({
      ok: taken.ok,
      actions: taken.actions,
      pending: hermesActions.pending,
      ...(taken.reason ? { reason: taken.reason } : {}),
    });
  }

  // 领租约：桥每次启动都来换一枚，老进程手里的租约随之作废。
  if (rest === 'hermes/lease') {
    if (method !== 'POST') return methodNotAllowed();
    return okResult({ ok: true, lease: hermesInteraction.issueLease() });
  }

  if (rest === 'hermes/snapshot') {
    if (method === 'GET') {
      const read = hermesInteraction.read();
      if (!read.available) {
        // 没有 / 过期：明确告诉调用方「先别信本地缓存」，不是 404
        return okResult({ ok: true, available: false, revision: read.revision, age_ms: read.ageMs });
      }
      return okResult({
        ok: true,
        available: true,
        revision: read.revision,
        age_ms: read.ageMs,
        snapshot: read.snapshot,
      });
    }
    if (method !== 'POST') return methodNotAllowed();
    let parsed: unknown;
    try {
      parsed = JSON.parse(body ?? '');
    } catch {
      return invalidJson();
    }
    if (typeof parsed !== 'object' || parsed === null) return invalidJson();
    const payload = parsed as Record<string, unknown>;
    const result = hermesInteraction.publish({
      lease: typeof payload.lease === 'string' ? payload.lease : '',
      epoch: typeof payload.epoch === 'string' ? payload.epoch : '',
      revision: typeof payload.revision === 'number' ? payload.revision : Number(payload.revision ?? 0),
      snapshot: payload.snapshot,
    });
    // 业务结论一律 200：调用方按 outcome 决定是重领租约还是补一版
    return okResult({
      ok: true,
      outcome: result.outcome,
      revision: result.revision,
      ...(result.message ? { message: result.message } : {}),
    });
  }

  return undefined;
}

/** 供路由导出用的失败应答（保持与其他领域一致的类型出口）。 */
export { failResult };
