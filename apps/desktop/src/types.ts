export type IssueStatus = "open" | "ignored" | "resolved" | "false_positive" | string

export type CandidateSummary = {
  network?: { intervened: number; solved: number; manual: number }
  total: number
  pending: number
  problems?: number
  diagnostic?: number
  attached?: number
  excluded?: number
  by_issue?: Record<string, number>
  automatic: number
  human: number
  reasons?: Record<string, number>
}

export type RecentProject = {
  candidate_summary?: CandidateSummary
  snapshot_available?: boolean
  run_id: string
  session_id: string
  project_id: string
  project_name: string
  input_root: string
  artifact_dir: string
  updated_at: string
  status: string
  sheet_count: number
  pair_count: number
  issue_count: number
  diagnostic_count?: number
  coverage_ratio?: number | null
}

export type ProjectRun = RecentProject & {
  created_at?: string
  metadata?: Record<string, unknown>
}

/** 问题涉及的一个图纸位置（后端 locations 数组的一项）。 */
export type IssueLocationRole = "conflict_party" | "other_party" | "table_row" | "wire" | "unnumbered_symbol"

export type IssueLocation = {
  location_id: string
  role: IssueLocationRole
  sheet_id: string | null
  file_id: string | null
  filename: string
  sheet_no: string
  sheet_title: string
  sheet_order: number | null
  terminal: string | null
  peer: string | null
  text_id: string | null
  point: number[] | null
  /** 对端端口的坐标（若有） */
  peer_point?: number[] | null
  wire: { line_group_id: string | null; start: number[] | null; end: number[] | null } | null
  bbox: number[] | null
  pair_id: string | null
  /** 仅 SuperWORKS 端口项提供 */
  port_id?: string | null
  renderable: boolean
}

export type IssueSummary = {
  issue_id: string
  rule_id: string
  issue_type: string
  title: string
  summary: string
  explanation: string
  recommended_action: string
  severity: string
  status: IssueStatus
  confidence: number
  sheet_id: string | null
  file_id: string | null
  filename: string
  sheet_no: string
  line_group_id: string | null
  left_value: string | null
  right_value: string | null
  primary_pair_id: string | null
  related_pair_ids: string[]
  sheet_ids: string[]
  values: string[]
  evidence_refs: Record<string, unknown>[]
  one_to_many_classification: string | null
  handling_class?: string | null
  handling_label?: string | null
  review_group_id?: string | null
  review_group_label?: string | null
  review_group_size?: number | null
  issue_family?: string | null
  /** 涉及的图纸位置；旧结果没有该字段时由 lib/issueLocations 从证据派生。 */
  locations?: IssueLocation[]
  evidence: Record<string, unknown>
}

export type PageFindingSummary = {
  sheet_id: string
  file_id: string | null
  filename: string
  sheet_no: string | null
  sheet_order: number
  sheet_title: string
  page_type: string
  page_type_confidence: number
  audit_role: string
  route_target: string
  layout_summary: Record<string, unknown>
  structure_summary: Record<string, unknown>
  recognition_strategy: string
  number_matching_strategy: string
  high_confidence_signals: string[]
  open_questions: string[]
  warnings: string[]
}

export type ProjectResult = {
  run: ProjectRun
  issues: IssueSummary[]
  page_findings: PageFindingSummary[]
  series_chains: SeriesChainReport | null
}

export type SeriesChainReport = {
  chain_count: number
  continuation_count: number
  chains: Array<Record<string, unknown>>
  [key: string]: unknown
}

export type ProjectSummary = {
  run: ProjectRun
  candidate_summary?: CandidateSummary
  issue_count: number
  page_finding_count: number
  issue_stats: IssueStats
  filter_options: IssueFilterOptions
}

export type RecognitionPageSummary = {
  sheet_id: string | null
  sheet_no: string | null
  filename: string | null
  coverage_ratio: number | null
  unclosed_count: number
}

export type RecognitionSummary = {
  coverage_ratio: number | null
  unclosed_count: number
  diagnostic_count: number
  by_rule: Record<string, number>
  by_presentation: Record<string, number>
  by_reason_code: Record<string, number>
  by_observation_reason_code?: Record<string, number>
  suppressed_count: number
  suppressed_by: Record<string, number>
  by_page: RecognitionPageSummary[]
}

export type DiagnosticPage = {
  run: ProjectRun
  items: IssueSummary[]
  total: number
  limit: number
  offset: number
  recognition_summary: RecognitionSummary
}

export type IssueStats = {
  total: number
  open_count: number
  serious_open_count: number
  resolved_count: number
  error_count: number
  warning_count: number
  review_count: number
  group_count: number
}

export type IssueFilterOptions = {
  severities: string[]
  rules: string[]
  statuses: string[]
  triages: string[]
}

export type IssueQuery = {
  search?: string | null
  severity?: string | null
  rule_id?: string | null
  status?: string | null
  triage?: string | null
  handling?: string | null
}

export type IssuePage = {
  run: ProjectRun
  items: IssueSummary[]
  total: number
  limit: number
  offset: number
}

export type IssueDetail = {
  run: ProjectRun
  issue: IssueSummary
}

export type PreviewPayload = {
  request_id: string
  project_id: string
  run_id?: string | null
  sheet_id: string | null
  issue_id: string | null
  preview_path?: string | null
  preview_svg?: string | null
  preview_src: string | null
  artifact_dir?: string
  focus_bbox?: number[]
  initial_focus_bbox?: number[]
  cropped_to_issue?: boolean
  source?: string
  lightweight?: boolean
  viewport_scale?: number
  overscan_factor?: number
  /** 图纸只能输出无定位摘要且几何数据缺失时为 true，界面应提示重新校验。 */
  geometry_missing?: boolean
  geometry_missing_message?: string | null
}

export type AnalyzeSessionRequest = {
  inputRoot: string
  sessionId?: string | null
}

export type AnalyzeSessionResult = {
  projects: RecentProject[]
}

export type RunStartedEvent = {
  event: "run_started"
  session_id: string
  input_root: string
  workspace_root: string
  include_audit: boolean
}

export type ProjectStartedEvent = {
  event: "project_started"
  project_root: string
  project_count?: number
}

export type ProjectArtifactsReadyEvent = {
  event: "project_artifacts_ready"
  session_id: string
  project_dir: string
}

export type ProgressEvent = {
  event: "progress"
  stage: string
  project_root?: string
  project_dir?: string
  file_count?: number
  conversion_counts?: Record<string, number>
  reused_page_count?: number
  sheet_count?: number
  text_count?: number
  line_count?: number
  block_count?: number
  polyline_count?: number
  warning_count?: number
  line_group_count?: number
  terminal_candidate_count?: number
  pair_candidate_count?: number
  pair_count?: number
  issue_count?: number
}

export type PageStartedEvent = {
  event: "page_started"
  stage: string
  file_id: string
  filename: string
  sheet_order?: number
}

export type PageFinishedEvent = {
  event: "page_finished"
  stage: string
  file_id: string
  filename: string
  status: string
  dxf_path?: string | null
}

export type WarningEvent = {
  event: "warning"
  stage: string
  file_id?: string
  filename?: string
  message: string
}

export type IssueFoundEvent = {
  event: "issue_found"
  project_dir?: string
  issue_id: string
  rule_id: string
  issue_type?: string
  severity: string
  title: string
  filename?: string
  sheet_no?: string
  sheet_title?: string
  left_value?: string | null
  right_value?: string | null
  confidence?: number
  one_to_many_classification?: string | null
  handling_class?: string | null
  line_start?: number[] | null
  line_end?: number[] | null
}

export type AuditFinishedEvent = {
  event: "audit_finished"
  project_dir: string
  audit_dir?: string
  issue_count: number
  diagnostic_count?: number
  coverage_ratio?: number | null
}

export type ProjectStoredEvent = {
  event: "project_stored"
  candidate_summary?: CandidateSummary
  session_id: string
  run_id: string
  project_id: string
  project_name: string
  artifact_dir: string
  sheet_count: number
  pair_count: number
  issue_count: number
  diagnostic_count?: number
  coverage_ratio?: number | null
}

export type RunFinishedEvent = {
  event: "run_finished"
  session_id: string
  project_count: number
  projects: RecentProject[]
}

export type IncompleteExtractionEvent = {
  event: "incomplete_extraction"
  project_root: string
  analysis_status: string
  incomplete_page_count: number
  failure_code_counts: Record<string, number>
}

export type SidecarEvent =
  | import("./lib/terminalRanker").RankingEvent
  | RunStartedEvent
  | ProjectStartedEvent
  | { event: "project_finished"; project_root: string; project_dir: string }
  | { event: "workspace_compacted" }
  | ProjectArtifactsReadyEvent
  | ProgressEvent
  | PageStartedEvent
  | PageFinishedEvent
  | WarningEvent
  | IssueFoundEvent
  | AuditFinishedEvent
  | ProjectStoredEvent
  | RunFinishedEvent
  | IncompleteExtractionEvent
