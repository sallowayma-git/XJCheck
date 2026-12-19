import { coordinateText, machineLabels, type MachinePrelabel } from "../lib/coverage"

const reasons: Record<string, string> = {
  instance_mismatch: "图块实例不匹配",
  marker_tolerance_boundary: "本端标记偏差超出复核容差",
  ambiguous_marker: "本端有多个标记",
  no_native_marker: "本端未找到原生标记",
  ambiguous_wire: "候选线段不唯一",
  no_wire: "未找到线段",
  missing_wire_record: "缺少对应线段记录",
  wire_unverified: "线段未验证",
  wire_geometry_mismatch: "线段几何不匹配",
  touch_tolerance_boundary: "接触偏差超出复核容差",
  endpoint_gap: "线端有间隙",
  far_tolerance_boundary: "远端标记偏差超出复核容差",
  ambiguous_far_marker: "远端有多个标记",
  no_native_far_marker: "远端未找到原生标记",
}

function CadDetails({ cad }: { cad: NonNullable<MachinePrelabel["cad"]> }) {
  const distances = [
    ["复核容差", cad.tolerance], ["候选点到标记", cad.marker_distance],
    ["候选点到线端", cad.distance], ["标记到线端", cad.marker_to_wire_distance],
    ["远端到标记", cad.far_marker_distance],
  ] as const
  return <>
    {cad.reasons.length > 0 && <div>{cad.reasons.map(r => reasons[r] || r).join("、")}</div>}
    <details>
      <summary>CAD 证据{cad.far && " · 远端 " + coordinateText([cad.far])}</summary>
      {([["本端", cad.near_markers], ["远端", cad.far_markers]] as const).map(([side, markers]) =>
        markers?.map(m => <div key={side + m.insert_handle + "/" + m.marker_handle}>
          {side} · 图块 {m.insert_handle} · 标记 {m.marker_handle} · CAD 标记值 {m.number || "空"}
        </div>))}
      {cad.far_adjacent_lines?.map(line => <div key={line.handle}>
        远端邻线 {line.handle} · {line.layer} · {line.at_endpoint ? "端点" : "线身"}
      </div>)}
      {distances.map(([label, value]) => value != null &&
        <div key={label}>{label}　{Number(value.toPrecision(6))}</div>)}
    </details>
  </>
}

export function MachineProposal({ hint }: { hint: MachinePrelabel }) {
  const rows = [
    ["建议", hint.suggestion], ["Terra", hint.responses?.terra],
    ["Luna", hint.responses?.luna], ["CAD", hint.cad],
  ] as const
  const values = { yes: "是", no: "否", unknown: "未知" }
  const markers = hint.cad?.near_markers
  const candidate = markers?.length === 1 && markers[0].number
  return (
    <section className="cov-machine">
      <strong>机器预标 · {machineLabels[hint.category]}</strong>　仅供参考
      <table aria-label="机器预标对比">
        <thead><tr><th>来源</th><th>是端口</th><th>本端接触</th><th>远端直达</th></tr></thead>
        <tbody>{rows.map(([name, answer]) => <tr key={name}>
          <th scope="row">{name}</th>
          {answer ? (["port", "touch", "direct"] as const).map(q =>
            <td key={q} data-vote={answer[q]}>{q === "direct" && answer[q] === "no" ? "未直达" : values[answer[q]]}</td>) : <td colSpan={3}>暂无数据</td>}
        </tr>)}</tbody>
      </table>
      {hint.unanimous_without_records && <div className="cov-clue">
        三方均判直连。预标时的原始快照未见配对或内部连接，当前核对结果见图下方。
        <div>{hint.unassigned_number ? <>原快照缺针脚序号。{candidate && <>CAD 标记值 <strong>{candidate}</strong> 仅用于定位。</>}</> : `原快照针脚序号 ${hint.native_records.port_number}。`}</div>
      </div>}
      <div className="muted" title={hint.direct_note}>
        直达指此段远端直接接到另一图块的针脚。接至母线、续线或分支也可能导通。未直达、缺少端口标记或微小间隙均不代表电气断路。
      </div>
      {hint.cad && <CadDetails cad={hint.cad} />}
      <details>
        <summary>模型理由与样本版本</summary>
        {(["terra", "luna"] as const).map(key => {
          const answer = hint.responses?.[key]
          return <div key={key}>
            <strong>{key === "terra" ? "Terra" : "Luna"}</strong>
            {answer ? <> · {answer.model} · 置信度 {answer.confidence}<div>{answer.reason}</div></> : " · 暂无原答"}
          </div>
        })}
        <div>样本版本　{hint.sample_version}</div>
        {hint.flags.length > 0 && <div>复核标记　{hint.flags.join(" · ")}</div>}
      </details>
    </section>
  )
}
