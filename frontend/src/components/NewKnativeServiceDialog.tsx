/*
 * Copyright Alejandro Martínez Corriá and the Thinkube contributors
 * SPDX-License-Identifier: Apache-2.0
 */

import { useState } from 'react'
import { ExternalLink, Loader2, Plus, Trash2 } from 'lucide-react'
import { TkButton } from 'thinkube-style/components/buttons-badges'
import { TkInput } from 'thinkube-style/components/forms-inputs'
import { TkErrorAlert, TkSuccessAlert } from 'thinkube-style/components/feedback'
import { TkDialogRoot, TkDialogContent, TkDialogHeader, TkDialogTitle, TkDialogFooter } from 'thinkube-style/components/modals-overlays'
import api from '../lib/axios'

interface EnvRow {
  name: string
  description: string
  default: string
}

interface CreatedService {
  template_name: string
  repo_url: string
  release: string
  files: string[]
}

const SIZES = ['small', 'medium', 'large', 'xlarge']

const EMPTY = {
  name: '',
  title: '',
  description: '',
  tags: '',
  minScale: '0',
  maxScale: '3',
  containerConcurrency: '0',
  timeoutSeconds: '60',
  size: 'small',
  tests: true,
  isPrivate: true,
}

/** Creates a Knative service template in a new GitHub repository (POST /templates/knative-service). */
export function NewKnativeServiceDialog({
  open,
  onOpenChange,
  onCreated,
}: {
  open: boolean
  onOpenChange: (open: boolean) => void
  onCreated: (created: CreatedService) => void
}) {
  const [form, setForm] = useState(EMPTY)
  const [env, setEnv] = useState<EnvRow[]>([])
  const [creating, setCreating] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [created, setCreated] = useState<CreatedService | null>(null)

  const set = (key: keyof typeof EMPTY, value: string | boolean) => setForm(f => ({ ...f, [key]: value }))
  const setEnvField = (i: number, key: keyof EnvRow, value: string) =>
    setEnv(rows => rows.map((row, j) => (j === i ? { ...row, [key]: value } : row)))

  const reset = () => {
    setForm(EMPTY)
    setEnv([])
    setError(null)
    setCreated(null)
  }

  const close = (next: boolean) => {
    if (!next && !creating) reset()
    onOpenChange(next)
  }

  const create = async () => {
    setCreating(true)
    setError(null)
    try {
      const response = await api.post('/templates/knative-service', {
        name: form.name.trim(),
        title: form.title.trim(),
        description: form.description.trim(),
        tags: form.tags.split(',').map(t => t.trim()).filter(Boolean),
        min_scale: Number(form.minScale),
        max_scale: Number(form.maxScale),
        container_concurrency: Number(form.containerConcurrency),
        timeout_seconds: Number(form.timeoutSeconds),
        size: form.size,
        tests: form.tests,
        env,
        private: form.isPrivate,
      })
      setCreated(response.data)
      onCreated(response.data)
    } catch (err: any) {
      setError(err.response?.data?.detail ?? err.message)
    } finally {
      setCreating(false)
    }
  }

  const disabled = creating || created !== null
  const ready = form.name.trim() && form.title.trim() && form.description.trim()

  const field = (label: string, key: keyof typeof EMPTY, placeholder: string, type = 'text', help?: string) => (
    <div className="space-y-1">
      <label className="text-sm font-medium">{label}</label>
      <TkInput
        type={type}
        value={String(form[key])}
        onChange={e => set(key, e.target.value)}
        placeholder={placeholder}
        disabled={disabled}
      />
      {help && <p className="text-xs opacity-60">{help}</p>}
    </div>
  )

  return (
    <TkDialogRoot open={open} onOpenChange={close}>
      <TkDialogContent className="max-w-2xl max-h-[90vh] overflow-y-auto">
        <TkDialogHeader>
          <TkDialogTitle>New Knative service</TkDialogTitle>
        </TkDialogHeader>

        <div className="space-y-4 py-2">
          <p className="text-sm text-muted-foreground">
            Creates a template repository on GitHub with manifest.yaml, thinkube.yaml, a Containerfile and a
            server with /health, tagged v0.1.0 and listed with your templates, ready to deploy.
          </p>

          {created && (
            <TkSuccessAlert title="Created">
              <p>{created.template_name} {created.release}: {created.files.join(', ')}</p>
              <a href={created.repo_url} target="_blank" rel="noopener noreferrer"
                className="inline-flex items-center gap-1 text-primary hover:underline mt-2">
                {created.repo_url} <ExternalLink className="h-3 w-3" />
              </a>
            </TkSuccessAlert>
          )}
          {error && <TkErrorAlert title="Not created"><p>{error}</p></TkErrorAlert>}

          {field('Repository name', 'name', 'tkt-my-service', 'text', 'Lowercase letters, digits and hyphens. A repository that exists is refused.')}
          {field('Title', 'title', 'My service')}
          {field('Description', 'description', 'What the service does')}
          {field('Tags', 'tags', 'ai, text (comma-separated)')}

          <div className="grid grid-cols-2 gap-4">
            {field('minScale', 'minScale', '0', 'number', '0 scales to zero when idle')}
            {field('maxScale', 'maxScale', '3', 'number')}
            {field('containerConcurrency', 'containerConcurrency', '0', 'number', 'Requests at once per pod; 0 is no limit')}
            {field('timeoutSeconds', 'timeoutSeconds', '60', 'number')}
          </div>

          <div className="space-y-1">
            <label className="text-sm font-medium" htmlFor="knative-size">Container size</label>
            <select
              id="knative-size"
              value={form.size}
              onChange={e => set('size', e.target.value)}
              disabled={disabled}
              className="w-full rounded-md border bg-background px-3 py-2 text-sm"
            >
              {SIZES.map(s => <option key={s} value={s}>{s}</option>)}
            </select>
          </div>

          <div className="flex items-center gap-2">
            <input type="checkbox" id="knative-tests" checked={form.tests}
              onChange={e => set('tests', e.target.checked)} disabled={disabled} className="rounded" />
            <label htmlFor="knative-tests" className="text-sm">Tests (the build runs them before the image is pushed)</label>
          </div>

          <div className="space-y-2">
            <div className="flex items-center justify-between">
              <span className="text-sm font-medium">Environment (spec.env)</span>
              <TkButton intent="secondary" size="sm" disabled={disabled}
                onClick={() => setEnv(rows => [...rows, { name: '', description: '', default: '' }])}>
                <Plus className="h-4 w-4" /> Variable
              </TkButton>
            </div>
            {env.map((row, i) => (
              <div key={i} className="grid grid-cols-[1fr_2fr_1fr_auto] gap-2">
                <TkInput value={row.name} placeholder="NAME" disabled={disabled}
                  onChange={e => setEnvField(i, 'name', e.target.value)} />
                <TkInput value={row.description} placeholder="Description" disabled={disabled}
                  onChange={e => setEnvField(i, 'description', e.target.value)} />
                <TkInput value={row.default} placeholder="Default" disabled={disabled}
                  onChange={e => setEnvField(i, 'default', e.target.value)} />
                <TkButton intent="ghost" size="sm" disabled={disabled} aria-label={`Remove ${row.name || 'variable'}`}
                  onClick={() => setEnv(rows => rows.filter((_, j) => j !== i))}>
                  <Trash2 className="h-4 w-4" />
                </TkButton>
              </div>
            ))}
          </div>

          <div className="flex items-center gap-2">
            <input type="checkbox" id="knative-private" checked={form.isPrivate}
              onChange={e => set('isPrivate', e.target.checked)} disabled={disabled} className="rounded" />
            <label htmlFor="knative-private" className="text-sm">Private repository</label>
          </div>
        </div>

        <TkDialogFooter>
          <TkButton intent="ghost" onClick={() => close(false)} disabled={creating}>
            {created ? 'Close' : 'Cancel'}
          </TkButton>
          {!created && (
            <TkButton onClick={create} disabled={!ready || creating}>
              {creating && <Loader2 className="h-4 w-4 animate-spin mr-2" />}
              {creating ? 'Creating...' : 'Create'}
            </TkButton>
          )}
        </TkDialogFooter>
      </TkDialogContent>
    </TkDialogRoot>
  )
}
