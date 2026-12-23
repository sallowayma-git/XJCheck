// Verify the staged executable even when the packaging command skips PyInstaller.
import { execFileSync } from 'node:child_process'
import { readFileSync } from 'node:fs'
import { fileURLToPath } from 'node:url'

const sidecar = fileURLToPath(new URL('../src-tauri/resources/sidecar/dwg-audit-sidecar.exe', import.meta.url))
const info = JSON.parse(execFileSync(sidecar, ['terminal-model-info'], {
  encoding: 'utf8',
  windowsHide: true,
  timeout: 60_000,
}))

for (const [kind, probe] of [['terminal', info], ['lead', info.lead], ['port_reader', info.port_reader]]) {
  const weights = readFileSync(new URL(`../../../src/dwg_audit/_${kind}_weights.py`, import.meta.url), 'utf8')
  const digest = /^SHA256\s*=\s*["']([a-f0-9]{64})["']/m.exec(weights)?.[1]
  if (!digest || digest !== probe?.sha256 || !Number.isFinite(probe.probe) || !probe.version) {
    throw new Error(`Embedded ${kind} model check failed. Rebuild the sidecar before packaging.`)
  }
  console.log('Verified embedded model', probe.version, probe.sha256)
}
