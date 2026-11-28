import { execFile } from 'node:child_process'
import { fileURLToPath } from 'node:url'
import { dirname, resolve } from 'node:path'

// 注意：这里刻意不 import @deepseek-ai/dsh-tools。
// 插件可能被链接到 dsh 安装目录之外（例如 /fs/... 下的仓库），Node 会从包自身位置
// 向上解析模块，找不到 dsh 自带的包。工具注册只要求 { name, description,
// parameters, output: { schema, render }, execute }，手写定义即可避免这个依赖。

const pkgDir = dirname(fileURLToPath(import.meta.url))
const pythonPath = resolve(pkgDir)

const ACTIONS = ['scan', 'plan', 'apply', 'verify', 'dedupe', 'lint']

/** 把一次 CLI 调用变成结构化结果。 */
function runCli(python, args, signal) {
  return new Promise((settle) => {
    execFile(
      python,
      ['-m', 'photo_organizer', ...args],
      {
        cwd: pkgDir,
        env: {
          ...process.env,
          PYTHONPATH: [pythonPath, process.env.PYTHONPATH].filter(Boolean).join(':'),
        },
        timeout: 30 * 60 * 1000,
        maxBuffer: 8 * 1024 * 1024,
        signal,
      },
      (error, stdout, stderr) => {
        const text = [stdout, stderr].filter(Boolean).join('\n').trim()
        if (error) {
          settle({
            ok: false,
            exitCode: typeof error.code === 'number' ? error.code : 1,
            output: text || String(error.message),
          })
        } else {
          settle({ ok: true, exitCode: 0, output: text })
        }
      },
    )
  })
}

export const name = 'photo-organizer'
export const inject = ['tools']

export function apply(ctx, config = {}) {
  const python = config.python ?? 'python3'

  const definition = {
    name: 'photo_organizer',
    description:
      'Organize a photo library on disk by year, event, month and category. '
      + 'Works on local disks and on network mounts (rclone/WebDAV, NFS, SMB, sshfs): '
      + 'the transport is detected from the mount type, so local disks use one atomic rename '
      + 'while network mounts use a two-step move plus a post-move check for leftover sources. '
      + 'Actions: scan (write a manifest), plan (compute moves without touching files), '
      + 'apply (execute a plan), verify (check content conservation and structure), '
      + 'dedupe (isolate byte-identical duplicates), lint (structure only). '
      + 'Dates come from EXIF and filenames; file modification time is ignored by default because '
      + 'it is usually the upload time. Event folders are never split by month. '
      + 'Always run plan and review it before apply.',
    parameters: {
      type: 'object',
      additionalProperties: false,
      required: ['action', 'root'],
      properties: {
        action: {
          type: 'string',
          enum: ACTIONS,
          description: 'Which phase to run.',
        },
        root: { type: 'string', description: 'Photo library root directory.' },
        transport: {
          type: 'string',
          enum: ['auto', 'local', 'network'],
          description: 'How files are moved: auto (default) reads the mount type; '
            + 'local uses one atomic rename; network uses the two-step move for rclone/WebDAV.',
        },
        plan: { type: 'string', description: 'Plan file for apply/rollback (default photo-plan.tsv).' },
        manifest: { type: 'string', description: 'Manifest file (default photo-manifest.tsv).' },
        events: { type: 'string', description: 'Event definitions: one "start<TAB>end<TAB>name" per line.' },
        dryRun: { type: 'boolean', description: 'For apply: report only, change nothing.' },
        pruneEmpty: { type: 'boolean', description: 'For apply: remove directories the moves emptied (old 人物/ and 其他/ scaffolding).' },
        batch: { type: 'integer', description: 'For apply: process at most N moves.' },
        trustMtime: { type: 'boolean', description: 'Allow file modification time as a last-resort date source.' },
      },
    },
    output: {
      schema: {
        type: 'object',
        additionalProperties: false,
        required: ['ok', 'exitCode', 'output'],
        properties: {
          ok: { type: 'boolean' },
          exitCode: { type: 'integer' },
          output: { type: 'string' },
        },
      },
      render: (_args, value) => [{
        type: 'text',
        text: value.output || (value.ok ? 'done' : `exit ${value.exitCode}`),
      }],
    },
    async execute(args, exec) {
      if (!ACTIONS.includes(args.action)) {
        throw new Error(`unknown action ${args.action}; expected one of ${ACTIONS.join(', ')}`)
      }
      const argv = [args.action, args.root]
      if (args.transport && args.transport !== 'auto') argv.push('--transport', args.transport)
      if (args.manifest) argv.push(args.action === 'scan' ? '--out' : '--manifest', args.manifest)
      if (args.plan) {
        if (args.action === 'plan') argv.push('--out', args.plan)
        else if (args.action === 'apply' || args.action === 'rollback') argv.push('--plan', args.plan)
      }
      if (args.events) argv.push('--events', args.events)
      if (args.dryRun && args.action === 'apply') argv.push('--dry-run')
      if (typeof args.batch === 'number' && args.action === 'apply') argv.push('--batch', String(args.batch))
      if (args.pruneEmpty && args.action === 'apply' && !args.dryRun) argv.push('--prune-empty')
      if (args.trustMtime && args.action === 'plan') argv.push('--trust-mtime')
      if (args.action === 'dedupe' && !args.dryRun) argv.push('--apply')
      return runCli(python, argv, exec.signal)
    },
  }

  ctx.tools.register(definition)
}

