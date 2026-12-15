// Verify the staged executable even when the packaging command skips PyInstaller.
import { execFileSync } from 'node:child_process'
import { readFileSync } from 'node:fs'
import { fileURLToPath } from 'node:url'

const weights = readFileSync(new URL('../../../src/dwg_audit/_terminal_weights.py', import.meta.url), 'utf8')
const digest = /^SHA256\s*=\s*["']([a-f0-9]{64})["']/m.exec(weights)?.[1]
const sidecar = fileURLToPath(new URL('../src-tauri/resources/sidecar/dwg-audit-sidecar.exe', import.meta.url))
const info = JSON.parse(execFileSync(sidecar, ['terminal-model-info'], {
  encoding: 'utf8',
  windowsHide: true,
  timeout: 60_000,
}))

if (!digest || digest !== info.sha256 || !Number.isFinite(info.probe) || !info.version) {
  throw new Error('Embedded terminal model check failed. Rebuild the sidecar before packaging.')
}
console.log('Verified embedded terminal model', info.version, info.sha256)
