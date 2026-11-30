/*
 * Copyright Alejandro Martínez Corriá and the Thinkube contributors
 * SPDX-License-Identifier: Apache-2.0
 */

import { isAxiosError } from 'axios';
import api from '@/lib/axios';

/** The tasks of a run: SFT and choice train a language model, tagging an encoder's tagger and parser. */
export type Task = 'sft' | 'choice' | 'tagging';

export interface BaseModel {
  id: string;
  name: string;
  params_b: number | null;
  context_length: number | null;
  description: string | null;
  license: string | null;
  /** The tasks a run on this base model can train */
  trains: Task[];
}

export interface GpuNode {
  name: string;
  gpu_count: number;
  total_memory_gb: number;
  ai_remaining_gb: number | null;
  loaded_models: string[];
  compute_capability: string | null;
  /** Its GPU computes NVFP4 (Blackwell, compute capability 10.0 and higher). */
  nvfp4: boolean;
}

export interface DatasetSplit {
  name: string;
  rows: number;
  bytes: number;
}

/** A dataset of the Datasets extension that a run can train on, described by its latest ready version. */
export interface Dataset {
  id: string;
  name: string;
  origin: string;
  version: number;
  splits: DatasetSplit[];
  mapping: { kind: string; columns: Record<string, string> };
}

/** A version of a dataset that a run can train on. */
export interface DatasetVersion {
  version: number;
  rows: number;
  splits: DatasetSplit[];
  made_by: 'import' | 'upload' | 'recipe';
  made_from: number | null;
  created_at: string;
  columns?: { name: string; type: string }[];
}

/** What a run read of its dataset. */
export interface RunDataset {
  id: string;
  name: string;
  version: number;
  format: 'messages' | 'text';
  train: { split: string; path: string; rows: number };
  /** A split of the dataset, or a choice run's evaluation set apart from it (with its name, version and the column
   * that groups its rows) */
  eval: { split: string; path: string; rows: number; id?: string; name?: string; version?: number;
          group_column?: string | null } | null;
}

export type ChatTarget = 'tuned' | 'base' | 'gguf' | 'nvfp4';

/** A served model the chat panel loads and unloads itself. */
export type ServedTarget = 'base' | 'gguf' | 'nvfp4';

export interface RunExport {
  model_id: string;
  quantization: 'Q8_0' | 'F16';
  node: string;
  job_id: string;
  status: RunStatus;
  error: string | null;
}

/** The run's model quantized to NVFP4, calibrated on rows of its own training split, served by vLLM on Blackwell. */
export interface Nvfp4Export {
  model_id: string;
  calibration_rows: number;
  node: string;
  job_id: string;
  status: RunStatus;
  error: string | null;
}

export interface ChatTurn {
  role: 'system' | 'user' | 'assistant';
  content: string;
}

export interface Preview {
  text: string;
  templated: boolean;
}

export type Method = 'lora' | 'qlora' | 'fp8' | 'nvfp4' | 'bottleneck';

/** The methods of a run on a language model (SFT, choice), and of a tagging run on an encoder */
export const LM_METHODS: Method[] = ['lora', 'qlora', 'fp8', 'nvfp4'];
export const TAGGING_METHODS: Method[] = ['bottleneck', 'lora'];

/** The task a run on a dataset of this mapping kind trains, as Forge's backend decides it */
export function taskOfKind(kind: string | undefined): Task {
  return kind === 'choice' ? 'choice' : kind === 'words' ? 'tagging' : 'sft';
}

/**
 * The scores of one epoch of a tagging run on its evaluation data (Meep²'s tagging-scores.jsonl): each tagging
 * task's accuracy by its name (upos, feats, lemma, ...), uas and las for the parser, the words scored, score (the
 * mean of the tasks' accuracies and LAS, which keep "best" ranks by) and the seconds the scoring took.
 */
export interface EpochScores {
  epoch: number;
  step: number;
  words?: number;
  score?: number;
  seconds?: number;
  [metric: string]: number | undefined;
}

/** The metrics of a tagging run's epoch records, in a stable order: the tasks' accuracies, then UAS and LAS */
export function epochMetrics(records: EpochScores[]): string[] {
  const skip = new Set(['epoch', 'step', 'words', 'score', 'seconds', 'uas', 'las']);
  const tasks = [...new Set(records.flatMap((r) => Object.keys(r)))].filter((k) => !skip.has(k)).sort();
  const parser = ['uas', 'las'].filter((k) => records.some((r) => r[k] !== undefined));
  return [...tasks, ...parser];
}

/** A new run: a Meep² job; auto mode decides every decision not named in `decisions`. */
export interface NewRun {
  name: string;
  dataset_id: string;
  dataset_version: number;
  train_split: string;
  eval_split: string | null;
  eval_holdout: number;
  base_model: string;
  method: Method;
  node: string;
  register: boolean;
  steps: number | null;
  epochs: number | null;
  decisions: Record<string, DecisionValue>;
  when: When;
  across_slots: boolean;
  priority: number;
  queue: boolean;
  /** Advanced: the person's choice; null lets Forge size the memory and the node give the cores. */
  memory_gb: number | null;
  cpu_cores: number | null;
  milestones: NewMilestones | null;
}

/** Meep²'s milestones of a new run: every `every` of the planned steps, and the evaluation set they score. */
export interface NewMilestones {
  every: number;
  eval_dataset_id: string | null;
  eval_dataset_version: number | null;
  eval_split: string;
  group_column: string | null;
  source_column: string | null;
  metrics: string[];
  /** A choice run's: the method whose weights answer the evaluation set, when not the training's */
  weights: Method | null;
  /** Milestones at growing distances: each next one at this factor times the step before; null for equal ones */
  growth: number | null;
}

/** A run's milestones as Forge keeps them. */
export interface RunMilestones {
  every: number;
  metrics: string[];
  eval: {
    id: string;
    name: string;
    version: number;
    split: string;
    rows: number;
    group_column: string | null;
    source_column: string | null;
  } | null;
}

/** A milestone Meep² made: its step, its folder and, with an evaluation, each group's scores. */
/** A milestone answering its rows, from Meep²'s status file: for which step, how many rows of how many are answered
 * (with several GPUs, the sum over the processes), and when it started. */
export interface MilestoneRunning {
  step: number;
  answered: number;
  rows: number;
  /** The rows answered so far by the rows' group ("all" for rows without one): how many answers are right of how
   * many; absent in the status of a Meep² before it counted them */
  groups?: Record<string, { right: number; of: number }>;
  started_at: string;
}

/** The time a running milestone has left at the pace of its rows so far, in seconds, as of the status file's update;
 * null before it has answered a row. */
export function milestoneLeft(running: MilestoneRunning, updated: string | null | undefined): number | null {
  if (!updated || running.answered <= 0) return null;
  const elapsed = (Date.parse(updated) - Date.parse(running.started_at)) / 1000;
  if (!(elapsed > 0)) return null;
  return ((running.rows - running.answered) * elapsed) / running.answered;
}

export interface MilestoneRecord {
  step: number;
  planned_steps: number;
  folder: string;
  seconds: number;
  rows?: number;
  scores?: Record<string, Record<string, number>>;
}

export type When = 'now' | 'slots';

export type DecisionValue = string | number | boolean | string[];

/** One decision of Meep²'s plan: what, why, and whether it is auto mode's or the person's. */
export interface Decision {
  name: string;
  label: string;
  value: DecisionValue | null;
  text: string;
  reason: string;
  by: 'auto' | 'user';
  auto_value: DecisionValue | null;
  auto_text: string;
}

export interface Plan {
  model: string;
  task: string;
  method: string;
  device: string;
  free_bytes: number | null;
  decisions: Decision[];
  seconds_per_step?: number | null;
  estimated_seconds?: number | null;
  /** The training's peaks, and the memory its job asks for (the peak and Meep²'s margin); null where Meep² cannot size it. */
  peak_gpu_bytes?: number | null;
  peak_host_bytes?: number | null;
  memory_request_bytes?: number | null;
}

/** Meep²'s status file, as the training last wrote it. */
export interface TrainingStatus {
  state: 'planning' | 'training' | 'stopping' | 'paused' | 'completed' | 'failed';
  step: number | null;
  total_steps: number | null;
  loss: number | null;
  seconds_per_step: number | null;
  eta_seconds: number | null;
  checkpoint: string | null;
  plan: Plan | null;
  error: string | null;
  updated: string | null;
  eval_loss?: number | null;
  eval_step?: number | null;
  /** A tagging run's: the scores of each epoch on its evaluation data, added by Forge's worker */
  epoch_scores?: EpochScores[];
  milestones?: MilestoneRecord[] | null;
  milestone_seconds?: number | null;
  next_milestone?: number | null;
  milestone_running?: MilestoneRunning | null;
}

/** A run's place in the training queue. */
export type RunState =
  | 'preprocessing'
  | 'planning'
  | 'revising'
  | 'planned'
  | 'queued'
  | 'running'
  | 'stopping'
  | 'paused'
  | 'completed'
  | 'failed'
  | 'cancelled';

export const RUN_STATES_OPEN: RunState[] = ['preprocessing', 'planning', 'revising', 'queued', 'running', 'stopping', 'paused'];

/** The preprocessing of a run's data by Meep² before its plan: tokenized, checked and cut once, into a folder keyed by
 * what made it; the key, folder, found and report come once its job has completed. */
export interface RunPreprocess {
  node: string;
  job_id: string;
  key?: string;
  folder?: string;
  /** Made before from the same inputs, and found; else built for this run. */
  found?: boolean;
  report?: {
    decision: { text: string; reason: string; value: Record<string, unknown> };
    rows: number;
    trained_rows: number;
    eval_rows: number | null;
    held: number;
  };
}

/** The decisions of a plan a person may set: fields of Meep²'s Recipe and Overrides, and of the job: eval_every, and
 * gpus, the GPUs of the node a choice job trains on. */
export const SETTABLE_DECISIONS = [
  'rank', 'alpha', 'dropout', 'learning_rate', 'schedule', 'warmup_steps', 'tokens_per_update', 'effective_batch',
  'optimizer', 'max_length', 'max_grad_norm', 'weight_decay', 'experts', 'answers_only', 'attention', 'liger',
  'padding_free', 'fused_lora', 'compile_layers', 'checkpointed_layers', 'selective_layers', 'micro_batch', 'milestone_engine',
  'eval_every', 'gpus',
];

/** The job field a person sets for a decision of the plan: its own name, but eval_every for "evaluation". */
export function decisionField(name: string): string {
  return name === 'evaluation' ? 'eval_every' : name;
}

export interface SlotWindow {
  node: string;
  start: string;
  end: string;
  slot_ids: string[];
}

export interface Slot {
  id: string;
  node: string;
  days: number[];
  start: string;
  end: string;
  timezone: string;
  next_window: SlotWindow | null;
}

export interface NewSlot {
  node: string;
  days: number[];
  start: string;
  end: string;
  timezone: string;
}

export interface WorkerStatus {
  connected: boolean;
  username?: string | null;
  connected_at?: string | null;
  last_tick: string | null;
  error: string | null;
}

/** 1 is the highest priority, 5 the lowest. */
export const PRIORITIES = [1, 2, 3, 4, 5];

export interface QueueNode {
  node: string;
  slot: SlotWindow | null;
  next_slot: SlotWindow | null;
  runs: Run[];
}

/** The state of a notebook job of Thinkube Control. */
export type RunStatus = 'starting' | 'running' | 'completed' | 'error' | 'cancelled' | 'lost';

/** One output of a notebook cell, as Jupyter gives it. */
export interface CellOutput {
  output_type: 'stream' | 'execute_result' | 'display_data' | 'error' | string;
  name?: string;
  text?: string;
  data?: Record<string, string>;
  ename?: string;
  evalue?: string;
  traceback?: string[];
}

export interface CellResult {
  success: boolean;
  cell_index: number;
  outputs: CellOutput[];
}

export interface Job {
  status: RunStatus;
  total_cells: number | null;
  completed_cells: number | null;
  failed_cell_index: number | null;
  error: string | null;
  results: CellResult[] | null;
}

/** The text a cell printed, with an error's name and message last. */
export function cellText(result: CellResult): string {
  return result.outputs
    .map((o) => {
      if (o.output_type === 'error') return `${o.ename}: ${o.evalue}`;
      if (o.text) return o.text;
      return o.data?.['text/plain'] ?? '';
    })
    .join('');
}

/** A task of Mill's tasks repository that a run executes, and the run of Mill that shows its progress. */
export interface RunTask {
  file: string;
  task: string | null;
  inputs: Record<string, string>;
  outputs: Record<string, string>;
  settings: Record<string, unknown>;
  limit: number | null;
  gpus: number;
  attempts: number;
  /** The id of the latest start of the run in Mill; null until it starts. */
  mill_run: string | null;
}

export interface Run {
  id: string;
  name: string;
  /** A fine-tune, or a task of Mill (whose fine-tune fields are null). */
  kind: 'finetune' | 'task';
  task: RunTask | null;
  /** Names and values attached to the run, such as the experiment it belongs to. */
  tags?: Record<string, string>;
  dataset_id: string;
  dataset_version: number;
  dataset: RunDataset | null;
  evaluation: { split?: string; holdout?: number; dataset?: { id: string; name: string; version: number; split: string;
                                                              rows: number; group_column: string | null } } | null;
  milestones: RunMilestones | null;
  base_model: string;
  method: Method;
  node: string;
  register: boolean;
  job_spec: Record<string, unknown> | null;
  preprocess: RunPreprocess | null;
  plan: Plan | null;
  plan_job_id: string | null;
  /** While the plan is revised, and after: the plan job whose plan the revision started from. */
  revises?: string | null;
  /** The earlier plan whose measurements the run's plan reuses (or, with measure_again, Meep²'s reason it does not). */
  reused_plan?: { job_id: string | null; run: string; node: string; measure_again?: string } | null;
  /** The person asked to measure again. */
  measure?: boolean;
  progress: TrainingStatus | null;
  when: When;
  across_slots: boolean;
  position: number | null;
  /** The run whose training loss this run's is compared with, step by step */
  reference_run_id: string | null;
  queue_on_plan: boolean;
  priority: number;
  paused_by: 'slot' | 'user' | 'preempted' | null;
  preempted_by: string | null;
  waiting: string | null;
  stop_requested_at: string | null;
  memory_gb: number | null;
  cpu_cores: number | null;
  /** The memory the training job asks for: the person's, or Meep²'s plan's; null while the plan does not size it. */
  training_memory_gb: number | null;
  /** Meep²'s memory line: what it asks for, and why. */
  memory_reason: string | null;
  eta_seconds: number | null;
  export: RunExport | null;
  nvfp4: Nvfp4Export | null;
  model_id: string | null;
  job_id: string | null;
  status: RunState;
  error: string | null;
  mlflow_run_id: string | null;
  created_by: string;
  created_at: string;
  started_at: string | null;
  finished_at: string | null;
  job?: Job | null;
}

export interface Point {
  step: number;
  value: number;
}

/** One window of the comparison with the reference run: each run's mean loss over its common steps */
export interface LossWindow {
  from: number;
  to: number;
  steps: number;
  mean: number;
  reference_mean: number;
  /** this run's mean less the reference's: negative where this run is lower */
  difference: number;
}

/** A run's training loss beside its reference run's, on the steps both logged */
export interface ReferenceComparison {
  reference: { id: string; name: string; status: string };
  window: number;
  common_steps: number;
  steps: number;
  reference_steps: number;
  mean_difference: number | null;
  lower_share: number | null;
  higher_share: number | null;
  equal_share: number | null;
  windows: LossWindow[];
  /** The evaluation losses, overall and by group, at the steps both runs evaluated, when both evaluate on one set
   * apart from their datasets; otherwise the differences say why not */
  evaluation?: {
    differences: string[];
    loss: EvalPair[];
    groups: Record<string, EvalPair[]>;
  };
}

/** One step both runs evaluated: this run's value, the reference's, and this run's less the reference's */
export interface EvalPair {
  step: number;
  value: number;
  reference_value: number;
  difference: number;
}

/** A run's name and the start of its id: several runs can share a name */
export function runLabel(run: { id: string; name: string }): string {
  return `${run.name} (${run.id.slice(0, 8)})`;
}

/** The two curves of a comparison by window, at the end step of each window, for CompareChart */
export function windowSeries(found: ReferenceComparison, run: { id: string; name: string }): { name: string; points: Point[] }[] {
  const at = (w: LossWindow) => w.from + w.steps - 1;
  return [
    { name: runLabel(run), points: found.windows.map((w) => ({ step: at(w), value: w.mean })) },
    { name: runLabel(found.reference), points: found.windows.map((w) => ({ step: at(w), value: w.reference_mean })) },
  ];
}

export interface Progress {
  mlflow_run_id: string;
  status: string;
  url: string;
  /** With recipe.train_group_column, a choice training also logs each training group's loss as loss/<group> */
  metrics: Record<'loss' | 'eval_loss' | 'learning_rate' | 'grad_norm' | 'epoch', Point[]> & Record<string, Point[]>;
}

/** The metric names of the training groups' losses a choice training logs (recipe.train_group_column), and of its
 * evaluation groups' losses (the evaluation rows' group) */
export const GROUP_LOSS_PREFIX = 'loss/';
export const EVAL_GROUP_LOSS_PREFIX = 'eval_loss/';

/** The groups' loss histories of a progress, by group (the metric's name after the prefix), in name order. */
export function groupLosses(progress: Progress | null | undefined,
                            prefix: string = GROUP_LOSS_PREFIX): { group: string; points: Point[] }[] {
  if (!progress) return [];
  return Object.keys(progress.metrics)
    .filter((k) => k.startsWith(prefix))
    .sort()
    .map((k) => ({ group: k.slice(prefix.length), points: progress.metrics[k] }));
}

/** The mean of the points over windows of `window` steps (steps 1 to window, then the next), each placed at the
 * last step of the window that has a point. */
export function windowMeans(points: Point[], window: number): Point[] {
  const out: { step: number; sum: number; count: number; start: number }[] = [];
  for (const p of points) {
    const start = Math.floor((p.step - 1) / window) * window + 1;
    const last = out[out.length - 1];
    if (last && last.start === start) {
      last.sum += p.value;
      last.count += 1;
      last.step = p.step;
    } else {
      out.push({ step: p.step, sum: p.value, count: 1, start });
    }
  }
  return out.map((w) => ({ step: w.step, value: w.sum / w.count }));
}

/** A model's entry in the LLM Gateway, as Control's model status gives it. */
export interface ModelStatus {
  model: {
    id: string;
    state: 'registered' | 'deployable' | 'loading' | 'available' | 'unloading' | string;
    backend_id: string | null;
    last_error: string | null;
  };
  backends: string[];
}

/** What Control answers to a load or an unload. */
export interface ModelChange {
  model_id: string;
  state: string;
  message: string;
}

/** A notebook job that has not ended. */
export const OPEN_STATES: RunStatus[] = ['starting', 'running'];

/** A duration in seconds as hours and minutes, such as "3 h 05 min". */
export function duration(seconds: number | null | undefined): string {
  if (seconds === null || seconds === undefined) return '–';
  const minutes = Math.round(seconds / 60);
  if (minutes < 60) return `${minutes} min`;
  return `${Math.floor(minutes / 60)} h ${String(minutes % 60).padStart(2, '0')} min`;
}

/** A plan's value of a decision as a person types it: a number, true or false, or a word. */
export function parseDecision(text: string, like: DecisionValue | null): DecisionValue {
  const trimmed = text.trim();
  if (typeof like === 'boolean' || trimmed === 'true' || trimmed === 'false') return trimmed === 'true';
  if (trimmed !== '' && !Number.isNaN(Number(trimmed))) return Number(trimmed);
  return trimmed;
}

/** The message the API gave for a failed call, or the error's own. Inside Thinkube Control the call
 * fails with an error of Control's own axios, which isAxiosError knows by its flag, not by its class. */
export function failure(e: unknown): string {
  if (isAxiosError(e)) {
    const detail = e.response?.data?.detail;
    if (typeof detail === 'string') return detail;
    if (detail) return JSON.stringify(detail);
    return e.message;
  }
  return e instanceof Error ? e.message : String(e);
}

export const forge = {
  models: () => api.get<BaseModel[]>('/models').then((r) => r.data),
  nodes: () => api.get<GpuNode[]>('/nodes').then((r) => r.data),
  datasets: () => api.get<Dataset[]>('/datasets').then((r) => r.data),
  datasetVersions: (datasetId: string) =>
    api.get<DatasetVersion[]>(`/datasets/${datasetId}/versions`).then((r) => r.data),
  preview: (datasetId: string, version: number, model: string, split: string) =>
    api.get<Preview>(`/datasets/${datasetId}/preview`, { params: { model, version, split } }).then((r) => r.data),
  runs: () => api.get<Run[]>('/runs').then((r) => r.data),
  run: (id: string) => api.get<Run>(`/runs/${id}`).then((r) => r.data),
  createRun: (run: NewRun) => api.post<Run>('/runs', run, { timeout: 120000 }).then((r) => r.data),
  replan: (id: string, decisions: Record<string, DecisionValue>, measure = false) =>
    api.post<Run>(`/runs/${id}/plan`, { decisions, measure }).then((r) => r.data),
  queueRun: (id: string, when?: When, across_slots?: boolean) =>
    api.post<Run>(`/runs/${id}/queue`, { when, across_slots }).then((r) => r.data),
  setPriority: (id: string, priority: number) => api.post<Run>(`/runs/${id}/priority`, { priority }).then((r) => r.data),
  /** The priority a run given none gets: the Scheduler's priority of Forge runs. */
  runPriority: () => api.get<{ priority: number }>('/run-priority').then((r) => r.data.priority),
  setResources: (id: string, memory_gb: number | null, cpu_cores: number | null) =>
    api.post<Run>(`/runs/${id}/resources`, { memory_gb, cpu_cores }).then((r) => r.data),
  pauseRun: (id: string) => api.post<Run>(`/runs/${id}/pause`).then((r) => r.data),
  resumeRun: (id: string) => api.post<Run>(`/runs/${id}/resume`).then((r) => r.data),
  cancelRun: (id: string) => api.post<Run>(`/runs/${id}/cancel`).then((r) => r.data),
  queue: () => api.get<{ nodes: QueueNode[]; worker: WorkerStatus }>('/queue').then((r) => r.data),
  reorder: (node: string, runs: string[]) => api.put<Run[]>(`/queue/${node}/order`, { runs }).then((r) => r.data),
  slots: () => api.get<Slot[]>('/slots').then((r) => r.data),
  createSlot: (slot: NewSlot) => api.post<Slot>('/slots', slot).then((r) => r.data),
  updateSlot: (id: string, slot: NewSlot) => api.put<Slot>(`/slots/${id}`, slot).then((r) => r.data),
  deleteSlot: (id: string) => api.delete(`/slots/${id}`).then((r) => r.data),
  worker: () => api.get<WorkerStatus>('/worker').then((r) => r.data),
  connectWorker: () => api.post<WorkerStatus>('/worker/connect').then((r) => r.data),
  disconnectWorker: () => api.delete<WorkerStatus>('/worker/connect').then((r) => r.data),
  progress: (id: string) => api.get<Progress | null>(`/runs/${id}/progress`).then((r) => r.data),
  setReference: (id: string, reference_run_id: string | null) =>
    api.put<Run>(`/runs/${id}/reference`, { reference_run_id }).then((r) => r.data),
  reference: (id: string, window: number) =>
    api.get<ReferenceComparison>(`/runs/${id}/reference`, { params: { window } }).then((r) => r.data),
  model: (id: string) => api.get<ModelStatus>(`/runs/${id}/model`).then((r) => r.data),
  loadModel: (id: string, node: string | null) =>
    api.post<ModelChange>(`/runs/${id}/model/load`, { node }).then((r) => r.data),
  unloadModel: (id: string) => api.post<ModelChange>(`/runs/${id}/model/unload`).then((r) => r.data),
  servedModel: (id: string, target: ServedTarget) => api.get<ModelStatus>(`/runs/${id}/${target}`).then((r) => r.data),
  loadServed: (id: string, target: ServedTarget) =>
    api.post<ModelChange>(`/runs/${id}/${target}/load`, { node: null }).then((r) => r.data),
  unloadServed: (id: string, target: ServedTarget) =>
    api.post<ModelChange>(`/runs/${id}/${target}/unload`).then((r) => r.data),
  exportNvfp4: (id: string, node: string, calibration_rows: number) =>
    api.post<Run>(`/runs/${id}/export/nvfp4`, { node, calibration_rows }, { timeout: 120000 }).then((r) => r.data),
  exportRun: (id: string, quantization: 'Q8_0' | 'F16', node: string) =>
    api.post<Run>(`/runs/${id}/export`, { quantization, node }).then((r) => r.data),
  chat: (id: string, target: ChatTarget, messages: ChatTurn[]) =>
    api
      .post<{ content: string }>(`/runs/${id}/chat`, { target, messages }, { timeout: 300000 })
      .then((r) => r.data),
};
