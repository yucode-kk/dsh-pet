/**
 * Interaction Center 面板的纯视图逻辑：从快照里挑「现在该看哪道题」、会话怎么排、
 * 点击要发什么、以及每一步到底算走到哪儿了。
 *
 * 这里只做纯函数，不碰 DOM、不发请求：桌面 helper 与测试共用同一份判定。
 * 一条铁律贯穿全文件：**宿主回了 accepted 只证明它收下了**，能不能说「已提交」
 * 只看 Hermes 桥给的回执；拿不准就说不确定，绝不把 HTTP 成功当成已作答。
 * @module dsh-pet/src/shared/hermes-interaction-view
 */
import type { InteractionRequestView, InteractionSessionView, InteractionSnapshot } from './hermes-interaction.ts';

/** 面板上可点的动作类型，与宿主 `ACTION_KINDS` 同源。 */
export type InteractionActionKind = 'answer' | 'focus' | 'pin' | 'unpin';

/** 提交给 `POST /hermes/action` 的载荷（字段名与宿主协议一致，别改名）。 */
export interface InteractionActionPayload {
  readonly action_id: string;
  readonly bridge_epoch: string;
  readonly revision: number;
  readonly profile_id: string;
  readonly session_id: string;
  readonly kind: InteractionActionKind;
  readonly request_id?: string;
  readonly question_id?: string;
  readonly option_id?: string;
  readonly answer_text?: string;
}

/** 宿主应答里可能出现的结论。 */
export type InteractionActionOutcome = 'accepted' | 'duplicate' | 'stale' | 'rejected' | 'unavailable';

/** 会话行：面板「会话管理」区一行。 */
export interface InteractionSessionRow {
  readonly key: string;
  readonly profile_id: string;
  readonly session_id: string;
  readonly title: string;
  readonly status: InteractionSessionView['status'];
  /** 状态的中文短标，直接贴到行上。 */
  readonly status_label: string;
  readonly pending_count: number;
  readonly pinned: boolean;
}

/** 会话键：与 Python 侧 `set_pinned` 的键一致（`profile|session`）。 */
export function sessionKey(profile_id: string, session_id: string): string {
  return `${profile_id}|${session_id}`;
}

const STATUS_LABELS: Record<string, string> = {
  working: '执行中',
  waiting: '等待回答',
  success: '已完成',
  error: '异常',
  unknown: '未知',
};

/** 只有这几种请求能由面板回答：别的（sudo / secret / 开放式）只能去 Hermes 原生界面。 */
function answerable(request: InteractionRequestView): boolean {
  return request.kind === 'clarify' && request.status !== 'native_only';
}

/**
 * 挑「当前请求」。
 *
 * 优先认服务端给的 `active_request_id`（调度已经算过优先级）；它指向的请求不在这一版里
 * （比如刚被答掉）就退回到最早到达的可答请求。全程只碰 clarify，后台工具事件不会顶上来。
 */
export function pickActiveRequest(snapshot: InteractionSnapshot | null | undefined): InteractionRequestView | null {
  if (!snapshot) return null;
  const requests = snapshot.requests.filter(answerable);
  if (!requests.length) return null;
  const active = requests.find((entry) => entry.request_id === snapshot.active_request_id);
  if (active) return active;
  return [...requests].sort((a, b) => a.created - b.created || a.request_id.localeCompare(b.request_id))[0];
}

/** 除当前请求以外的其它待处理请求，按到达时间排，供「待处理」区列出。 */
export function pendingRequests(
  snapshot: InteractionSnapshot | null | undefined,
  active_request_id?: string | null,
): InteractionRequestView[] {
  if (!snapshot) return [];
  const skip = active_request_id ?? pickActiveRequest(snapshot)?.request_id ?? null;
  return snapshot.requests
    .filter((entry) => entry.request_id !== skip && entry.status !== 'native_only')
    .sort((a, b) => a.created - b.created || a.request_id.localeCompare(b.request_id));
}

/**
 * 会话行：等待回答的排前面，其次按最近活动倒序，再按标题排，保证顺序稳定。
 * 图钉标记只影响显示，不在前端重排——调度归服务端，面板别自作主张。
 */
export function sessionRows(snapshot: InteractionSnapshot | null | undefined): InteractionSessionRow[] {
  if (!snapshot) return [];
  const pinned = new Set(snapshot.pinned_sessions ?? []);
  const rows = snapshot.sessions.map((session) => {
    const key = sessionKey(session.profile_id, session.session_id);
    return {
      key,
      profile_id: session.profile_id,
      session_id: session.session_id,
      title: session.title,
      status: session.status,
      status_label: STATUS_LABELS[session.status] ?? '未知',
      pending_count: session.pending_count,
      pinned: pinned.has(key),
    };
  });
  const rank = (row: InteractionSessionRow): number => (row.pending_count > 0 || row.status === 'waiting' ? 0 : 1);
  return rows.sort(
    (a, b) =>
      rank(a) - rank(b) ||
      b.pending_count - a.pending_count ||
      a.title.localeCompare(b.title) ||
      a.key.localeCompare(b.key),
  );
}

/** 头部摘要：「4 个会话 · 2 个待处理」。 */
export function snapshotSummary(snapshot: InteractionSnapshot | null | undefined): string {
  if (!snapshot) return '暂无快照';
  const sessions = snapshot.sessions.length;
  const pending = snapshot.pending_total;
  const tail = snapshot.truncated ? ' · 已截断' : '';
  return `${sessions} 个会话 · ${pending} 个待处理${tail}`;
}

/**
 * 组一条 `answer` 动作。
 *
 * `question_id` 与 `option_id` 必须来自**这一版快照**：宿主会拿它们和当前题比对，
 * 上一题的同名选项会被判 `question-moved`，这正是防串答的那道闸。
 */
export function buildAnswerAction(
  snapshot: InteractionSnapshot,
  request: InteractionRequestView,
  option_id: string,
  action_id: string,
): InteractionActionPayload | null {
  const question = request.question;
  if (!question) return null;
  if (!question.options.some((option) => option.option_id === option_id)) return null;
  if (snapshot.bridge_epoch !== request.bridge_epoch) return null;
  return {
    action_id,
    bridge_epoch: snapshot.bridge_epoch,
    revision: snapshot.revision,
    profile_id: request.profile_id,
    session_id: request.session_id,
    kind: 'answer',
    request_id: request.request_id,
    question_id: question.question_id,
    option_id,
  };
}

/** 组一条开放式问题的自由文本 `answer` 动作（``answer_text`` 承载用户输入）。 */
export function buildAnswerTextAction(
  snapshot: InteractionSnapshot,
  request: InteractionRequestView,
  answer_text: string,
  action_id: string,
): InteractionActionPayload | null {
  const question = request.question;
  if (!question || !question.open_ended) return null;
  if (!answer_text.trim()) return null;
  if (snapshot.bridge_epoch !== request.bridge_epoch) return null;
  return {
    action_id,
    bridge_epoch: snapshot.bridge_epoch,
    revision: snapshot.revision,
    profile_id: request.profile_id,
    session_id: request.session_id,
    kind: 'answer',
    request_id: request.request_id,
    question_id: question.question_id,
    answer_text,
  };
}

/** 组一条 `pin` / `unpin` 动作：钉的是会话，不带 request_id。 */
export function buildPinAction(
  snapshot: InteractionSnapshot,
  session: { readonly profile_id: string; readonly session_id: string },
  kind: 'pin' | 'unpin',
  action_id: string,
): InteractionActionPayload {
  return {
    action_id,
    bridge_epoch: snapshot.bridge_epoch,
    revision: snapshot.revision,
    profile_id: session.profile_id,
    session_id: session.session_id,
    kind,
  };
}

/**
 * 动作提交后该说什么。
 *
 * 五档话术对应计划里的五个阶段，别混用：`accepted` 只是「桌宠已发送、宿主已接收」，
 * 真正落到 Hermes 要等回执（见 `receiptStage`）。`stale` / `rejected` 一律明说是失效，
 * 让用户回原生界面看，而不是让他以为答上了。
 */
export function actionStage(outcome: InteractionActionOutcome | null, message?: string | null): string {
  const detail = typeof message === 'string' && message ? `（${message}）` : '';
  switch (outcome) {
    case 'accepted':
      return '已发送，宿主已接收；等 Hermes 确认。';
    case 'duplicate':
      return '这次点击之前已经发过，没有重复提交。';
    case 'stale':
      return `请求已变化，这次点击作废${detail}。`;
    case 'rejected':
      return `宿主没有接受这次操作${detail}。`;
    case 'unavailable':
      return '桌宠这边不可用，操作没有送出去。';
    default:
      return '发送结果未知，请看最新状态或去 Hermes 界面确认。';
  }
}

/** Hermes 桥回执 → 最终状态文案。 */
export function receiptStage(status: string | null | undefined): string {
  switch (status) {
    case 'submitted':
      return 'Hermes 已提交这道回答。';
    case 'resolved':
      return '这道题已经处理完了。';
    case 'rejected':
      return 'Hermes 没有接受这道回答（可能已在原生界面作答）。';
    case 'unknown':
      return 'Hermes 那边状态不明，请到原生界面核对。';
    default:
      return '等 Hermes 确认中…';
  }
}

/** 生成一个动作 id：时间戳 + 随机段，仅用于宿主侧幂等。 */
export function nextActionId(prefix: string, now: number, random: number): string {
  const tail = Math.floor(Math.abs(random) * 0xffff)
    .toString(16)
    .padStart(4, '0');
  return `${prefix}-${Math.floor(now).toString(36)}-${tail}`;
}
