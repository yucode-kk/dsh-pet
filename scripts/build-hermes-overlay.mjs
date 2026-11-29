#!/usr/bin/env node
/**
 * 把 dsh-pet 的交互中心产物复制到 hermes/overlay/，随插件子目录一起分发。
 *
 * 市场安装 `npm ci` 装的是上游 dsh-pet（无交互中心），首启时 sidecar 用这份 overlay
 * 覆盖上游包的对应文件，让市场版和仓库根版功能一致。
 *
 * 复制前先跑 dsh-pet 的构建（bundle + build:desktop-core），保证 overlay 里的产物是
 * 最新的。产物清单必须和 sidecar._apply_overlay 的覆盖目标一致：lib/standalone.js 是
 * 独立模式入口（含 /hermes/* 路由），runtime/electron-helper/ 是桌面 Helper 的渲染层。
 *
 * @module scripts/build-hermes-overlay
 */
import { spawnSync } from 'node:child_process';
import { cpSync, mkdirSync, rmSync, existsSync } from 'node:fs';
import { join, resolve, dirname } from 'node:path';
import { fileURLToPath } from 'node:url';

const REPO = resolve(fileURLToPath(new URL('..', import.meta.url)));
const PET = join(REPO, 'dsh-pet');
const OVERLAY = join(REPO, 'hermes', 'overlay');
const NPM = process.platform === 'win32' ? 'npm.cmd' : 'npm';

// 1) 构建 dsh-pet：lib/standalone.js（tsdown bundle）与 shared-core.js（rolldown）。
for (const script of ['bundle', 'build:desktop-core']) {
  // Windows 上 npm 是 npm.cmd 批处理，spawnSync 直接 spawn 会 ENOENT，得走 shell。
  const done = spawnSync(NPM, ['run', script], { cwd: PET, stdio: 'inherit', shell: true });
  if (done.status !== 0) {
    console.error(`[build-hermes-overlay] npm run ${script} 失败（退出码 ${done.status}）`);
    process.exit(1);
  }
}

// 2) 覆盖式重建 overlay，清掉上次构建残留的旧文件。
rmSync(OVERLAY, { recursive: true, force: true });

// 3) 复制交互中心产物。清单与 sidecar._apply_overlay 的覆盖目标一一对应。
const FILES = [
  'lib/standalone.js',
  'runtime/electron-helper/shared-core.js',
  'runtime/electron-helper/sprite/hermes-inbox.js',
  'runtime/electron-helper/index.html',
  'runtime/electron-helper/events.js',
];
let copied = 0;
for (const rel of FILES) {
  const src = join(PET, rel);
  if (!existsSync(src)) {
    console.error(`[build-hermes-overlay] 缺少产物 ${src}；dsh-pet 构建不完整。`);
    process.exit(1);
  }
  const dst = join(OVERLAY, rel);
  mkdirSync(dirname(dst), { recursive: true });
  cpSync(src, dst);
  copied += 1;
  console.log(`[build-hermes-overlay] ✓ ${rel}`);
}
console.log(`[build-hermes-overlay] ✓ overlay 已更新（${copied} 个文件 → hermes/overlay/）`);
