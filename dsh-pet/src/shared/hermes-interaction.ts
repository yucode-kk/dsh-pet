/**
 * Hermes Interaction 快照的纯逻辑：形状、上限与归一化。
 *
 * 只做「能不能收 / 收进来长什么样」：不读配置、不碰网络、不建状态，方便宿主路由与
 * 渲染端共用同一套判定。所有裁剪都是显式且可观测的——超限一律置 `truncated`，
 * 绝不把截断过的题面当成完整题面。
 * @module dsh-pet/src/shared/hermes-interaction
 */

/** 快照协议版本：形状变了就加一，两端按它决定认不认。 */
export const SNAPSHOT_VERSION = 1;

/** 单份快照的硬上限（POST 侧先按它裁，GET 侧再按它兜一次）。 */
export const SNAPSHOT_LIMITS = {
  /** 最多几条待处理请求。 */
  requests: 64,
  /** 最多几个会话。 */
  sessions: 256,
  /** 单条题面 / 选项文本的最大码点数。 */
  questionChars: 2048,
  optionChars: 512,
  /** 序列化后的最大字节数。 */
  bytes: 128 * 1024,
} as const;

/** 请求身份：跨 profile / 会话 / 请求 / 题目四级唯一。 */
export interface InteractionIdentity {
  readonly bridge_epoch: string;
  readonly profile_id: string;
  readonly session_id: string;
  readonly request_id: string;
}

/** 一条待处理请求的视图。 */
export interface InteractionRequestView extends InteractionIdentity {
  readonly kind: string;
  readonly status: 'waiting' | 'submitting' | 'native_only';
  readonly created: number;
  readonly active: boolean;
  readonly title: string;
  readonly revision: number;
  /** 题面：普通 clarify（含开放式）才有；sudo / secret 一律不带。 */
  readonly question?: {
    readonly question_id: string;
    readonly text: string;
    readonly index: number;
    readonly total: number;
    readonly options: readonly { readonly option_id: string; readonly label: string }[];
    /** 开放式问题（无选项）：面板渲染输入框，答案走 answer_text。 */
    readonly open_ended?: boolean;
  };
}

/** 一个会话的视图。 */
export interface InteractionSessionView {
  readonly profile_id: string;
  readonly session_id: string;
  readonly title: string;
  readonly status: 'working' | 'waiting' | 'success' | 'error' | 'unknown';
  readonly pending_count: number;
  readonly last_event_time: number;
}

/** 完整快照。 */
export interface InteractionSnapshot {
  readonly version: number;
  readonly bridge_epoch: string;
  readonly revision: number;
  readonly sessions: readonly InteractionSessionView[];
  readonly requests: readonly InteractionRequestView[];
  readonly pending_total: number;
  readonly truncated: boolean;
  readonly active_request_id: string | null;
  readonly pinned_session_id: string | null;
  /** 用户固定（图钉）的会话键：`profile|session`，调度打平时它们优先。 */
  readonly pinned_sessions?: readonly string[];
}

/** 归一化结论：`ok:false` 时不收，理由直接进应答。 */
export type NormalizeResult =
  | { ok: true; snapshot: InteractionSnapshot }
  | { ok: false; reason: 'bad-shape' | 'bad-version' | 'too-large'; message: string };

const STATUSES = new Set(['waiting', 'submitting', 'native_only']);
const SESSION_STATUSES = new Set(['working', 'waiting', 'success', 'error', 'unknown']);

function asText(value: unknown, limit: number): string {
  const text = typeof value === 'string' ? value : value === undefined || value === null ? '' : String(value);
  // 码点裁剪：代理对不会被劈成半个字符
  return Array.from(text).slice(0, limit).join('');
}

function asNumber(value: unknown, fallback: number): number {
  const num = typeof value === 'number' ? value : Number(value);
  return Number.isFinite(num) ? num : fallback;
}

function asId(value: unknown): string {
  return typeof value === 'string' ? value : '';
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

function normalizeOptions(raw: unknown, limit: number): { option_id: string; label: string }[] {
  if (!Array.isArray(raw)) return [];
  const out: { option_id: string; label: string }[] = [];
  for (const entry of raw.slice(0, limit)) {
    if (!isRecord(entry)) continue;
    out.push({
      option_id: asId(entry.option_id),
      label: asText(entry.label, SNAPSHOT_LIMITS.optionChars),
    });
  }
  return out;
}

/**
 * 把上报体归一化成可下发的快照。
 *
 * 逐字段校验与裁剪，任何一处不合规都只丢弃那一项，不整份失败；只有「根本不是对象」、
 * 版本不认、或裁剪后仍超字节上限才拒绝。
 */
export function normalizeSnapshot(raw: unknown): NormalizeResult {
  if (!isRecord(raw)) return { ok: false, reason: 'bad-shape', message: '快照必须是对象' };
  if (raw.version !== SNAPSHOT_VERSION) {
    return { ok: false, reason: 'bad-version', message: `只认 version=${SNAPSHOT_VERSION}` };
  }
  let truncated = raw.truncated === true;

  const sessions: InteractionSessionView[] = [];
  const rawSessions = Array.isArray(raw.sessions) ? raw.sessions : [];
  if (rawSessions.length > SNAPSHOT_LIMITS.sessions) truncated = true;
  for (const entry of rawSessions.slice(0, SNAPSHOT_LIMITS.sessions)) {
    if (!isRecord(entry)) continue;
    const sessionId = asId(entry.session_id);
    if (!sessionId) continue;
    const status = asText(entry.status, 16);
    sessions.push({
      profile_id: asId(entry.profile_id),
      session_id: sessionId,
      title: asText(entry.title, 120),
      status: SESSION_STATUSES.has(status) ? (status as InteractionSessionView['status']) : 'unknown',
      pending_count: Math.max(0, Math.floor(asNumber(entry.pending_count, 0))),
      last_event_time: asNumber(entry.last_event_time, 0),
    });
  }

  const requests: InteractionRequestView[] = [];
  const rawRequests = Array.isArray(raw.requests) ? raw.requests : [];
  if (rawRequests.length > SNAPSHOT_LIMITS.requests) truncated = true;
  for (const entry of rawRequests.slice(0, SNAPSHOT_LIMITS.requests)) {
    if (!isRecord(entry)) continue;
    const requestId = asId(entry.request_id);
    if (!requestId) continue;
    const status = asText(entry.status, 16);
    const questionRaw = entry.question;
    let question: InteractionRequestView['question'];
    if (isRecord(questionRaw)) {
      const text = asText(questionRaw.text, SNAPSHOT_LIMITS.questionChars);
      if (text.length < String(questionRaw.text ?? '').length) truncated = true;
      const options = normalizeOptions(questionRaw.options, SNAPSHOT_LIMITS.requests);
      question = {
        question_id: asId(questionRaw.question_id),
        text,
        index: Math.max(0, Math.floor(asNumber(questionRaw.index, 0))),
        total: Math.max(0, Math.floor(asNumber(questionRaw.total, 0))),
        options,
        ...(questionRaw.open_ended === true ? { open_ended: true } : {}),
      };
    }
    requests.push({
      bridge_epoch: asId(entry.bridge_epoch),
      profile_id: asId(entry.profile_id),
      session_id: asId(entry.session_id),
      request_id: requestId,
      kind: asText(entry.kind, 32),
      status: STATUSES.has(status) ? (status as InteractionRequestView['status']) : 'waiting',
      created: asNumber(entry.created, 0),
      active: entry.active === true,
      title: asText(entry.title, 120),
      revision: Math.max(0, Math.floor(asNumber(entry.revision, 0))),
      ...(question ? { question } : {}),
    });
  }

  const activeId = raw.active_request_id;
  const snapshot: InteractionSnapshot = {
    version: SNAPSHOT_VERSION,
    bridge_epoch: asId(raw.bridge_epoch),
    revision: Math.max(0, Math.floor(asNumber(raw.revision, 0))),
    sessions,
    requests,
    pending_total: Math.max(0, Math.floor(asNumber(raw.pending_total, requests.length))),
    truncated,
    active_request_id: typeof activeId === 'string' && activeId ? activeId : null,
    pinned_sessions: Array.isArray(raw.pinned_sessions)
      ? raw.pinned_sessions.filter((entry): entry is string => typeof entry === 'string').slice(0, 256)
      : [],
    pinned_session_id:
      typeof raw.pinned_session_id === 'string' && raw.pinned_session_id ? raw.pinned_session_id : null,
  };

  if (Buffer.byteLength(JSON.stringify(snapshot), 'utf8') > SNAPSHOT_LIMITS.bytes) {
    return { ok: false, reason: 'too-large', message: '快照超过 128 KiB' };
  }
  return { ok: true, snapshot };
}
