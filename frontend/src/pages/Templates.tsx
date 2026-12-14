/*
 * Copyright Alejandro Martínez Corriá and the Thinkube contributors
 * SPDX-License-Identifier: Apache-2.0
 */

import { useState, useEffect, useRef, useCallback } from 'react'
import { useSearchParams } from 'react-router-dom'
import { Loader2, Upload, ExternalLink, Check, Trash2 } from 'lucide-react'
import { TkButton } from 'thinkube-style/components/buttons-badges'
import { TkCard, TkCardHeader, TkCardTitle, TkCardContent, TkCardFooter } from 'thinkube-style/components/cards-data'
import { TkInput, TkCheckbox, TkLabel } from 'thinkube-style/components/forms-inputs'
import { TkInfoAlert, TkErrorAlert, TkSuccessAlert, TkWarningAlert } from 'thinkube-style/components/feedback'
import { TkPageWrapper } from 'thinkube-style/components/utilities'
import { TkDialogRoot, TkDialogContent, TkDialogHeader, TkDialogTitle, TkDialogFooter, TkTooltip } from 'thinkube-style/components/modals-overlays'
import { TkBrandIcon } from 'thinkube-style/components/brand-icons'
import { TemplateParameterForm } from '../components/TemplateParameterForm'
import { PlaybookExecutor, type PlaybookExecutorHandle } from '../components/PlaybookExecutor'
import { AppCard } from '../components/AppCard'
import { NewKnativeServiceDialog } from '../components/NewKnativeServiceDialog'
import api from '../lib/axios'

const CARD_GRID = 'grid grid-cols-[repeat(auto-fill,minmax(18rem,1fr))] *:max-w-[22rem] gap-x-4 gap-y-6 pt-2'

// A deployed template is one of the user's apps, so its logo has that type's colour.
const TEMPLATE_ICON = <TkBrandIcon icon="tk_logo" alt="" size={40} color="var(--service-type-user)" />

function deploymentTypeLabel(type?: string) {
  if (type === 'knative') return 'Knative'
  if (type === 'component') return 'Component'
  return 'App'
}

interface TemplateInfo {
  name: string
  description: string
  owner: string
}

interface TemplateMetadata {
  metadata: {
    description?: string
  }
  parameters: Array<{
    name: string
    type: 'str' | 'int' | 'bool' | 'choice'
    default?: string | number | boolean
    description?: string
    required?: boolean
    placeholder?: string
    pattern?: string
    minLength?: number
    maxLength?: number
    min?: number
    max?: number
    choices?: string[]
    group?: string
    order?: number
  }>
}

type DeployConfig = Record<string, string | number | boolean>

// The answer of DELETE /templates/apps/{name}: every step with its result
// ("removed: ...", "not found", "failed: <reason>" or "kept: <reason>").
interface DeleteAppReport {
  app: string
  status: 'deleted' | 'incomplete'
  message: string
  steps: Array<{ step: string; result: string }>
  not_removed: string[]
  kept: string[]
}

// Deleting an app waits for its namespace to go, which takes longer than the client's default timeout.
const DELETE_APP_TIMEOUT_MS = 300000

interface AvailableTemplate {
  name: string
  description: string
  url: string
  org: string
  deployment_type: 'app' | 'knative' | 'component'
  fixed_name?: string
  source: 'platform' | 'user'
  // The newest release tag (vMAJOR.MINOR.PATCH); null while the template has none.
  version: string | null
}

interface DeployedApp {
  name: string
  path: string
  has_thinkube_yaml: boolean
  has_manifest_yaml: boolean
  description?: string
  deployment_type?: string
}

export default function Templates() {
  const [searchParams, setSearchParams] = useSearchParams()
  const [showDeployForm, setShowDeployForm] = useState(false)
  const [templateUrl, setTemplateUrl] = useState('')
  const [templateInfo, setTemplateInfo] = useState<TemplateInfo | null>(null)
  const [templateMetadata, setTemplateMetadata] = useState<TemplateMetadata | null>(null)
  const [loadingMetadata, setLoadingMetadata] = useState(false)
  const [manualTemplateUrl, setManualTemplateUrl] = useState('')
  const [isDeploying, setIsDeploying] = useState(false)
  const [deploymentId, setDeploymentId] = useState<string | null>(null)
  const [deploymentFailed, setDeploymentFailed] = useState(false)
  const [availableTemplates, setAvailableTemplates] = useState<AvailableTemplate[]>([])
  const [loadingTemplates, setLoadingTemplates] = useState(false)
  const [deployConfig, setDeployConfig] = useState<DeployConfig>({
    project_name: '',
    project_description: ''
  })

  // New Knative service: the dialog, and a counter that reloads the template list when one is created
  const [showNewKnative, setShowNewKnative] = useState(false)
  const [templatesVersion, setTemplatesVersion] = useState(0)

  // Publish as Template state
  const [deployedApps, setDeployedApps] = useState<DeployedApp[]>([])
  const [loadingApps, setLoadingApps] = useState(false)
  const [showPublishDialog, setShowPublishDialog] = useState(false)
  const [publishApp, setPublishApp] = useState<DeployedApp | null>(null)
  const [publishTemplateName, setPublishTemplateName] = useState('')
  const [publishDescription, setPublishDescription] = useState('')
  const [publishTags, setPublishTags] = useState('')
  const [publishPrivate, setPublishPrivate] = useState(true)
  const [isPublishing, setIsPublishing] = useState(false)
  const [publishResult, setPublishResult] = useState<{ status: string; repo_url?: string; message?: string } | null>(null)

  // Delete app state
  const [deleteApp, setDeleteApp] = useState<DeployedApp | null>(null)
  const [deleteConfirmName, setDeleteConfirmName] = useState('')
  const [deleteRepository, setDeleteRepository] = useState(false)
  const [deleteDatabases, setDeleteDatabases] = useState(false)
  const [isDeletingApp, setIsDeletingApp] = useState(false)
  const [deleteReport, setDeleteReport] = useState<DeleteAppReport | null>(null)
  const [deleteError, setDeleteError] = useState<string | null>(null)

  const playbookExecutorRef = useRef<PlaybookExecutorHandle>(null!)
  const isLoadingRef = useRef(false) // Prevent concurrent loads

  // Compute domain name
  const domainName = typeof window !== 'undefined'
    ? window.location.hostname.replace('control.', '')
    : 'thinkube.com'

  // Determine if current template is a component
  const selectedTemplate = availableTemplates.find(t => t.url === templateUrl)
  const isComponent = selectedTemplate?.deployment_type === 'component'

  // Check if config is valid
  const isValidConfig =
    templateMetadata &&
    deployConfig.project_name &&
    /^[a-z][a-z0-9-]*$/.test(String(deployConfig.project_name))

  const isValidUrl = (url: string): boolean => {
    try {
      const u = new URL(url)
      return u.hostname === 'github.com' && u.pathname.split('/').length >= 3
    } catch {
      return false
    }
  }

  // Load template information - must be called with explicit URL parameter
  const loadTemplate = useCallback(async (url: string) => {
    if (!isValidUrl(url)) {
      console.error('Invalid URL provided to loadTemplate:', url)
      return
    }

    // Prevent concurrent calls
    if (isLoadingRef.current) {
      console.log('Already loading template, skipping duplicate call')
      return
    }

    isLoadingRef.current = true
    setTemplateUrl(url)
    setShowDeployForm(true)
    setLoadingMetadata(true)
    setTemplateMetadata(null)

    // Extract repo info from URL
    const parts = url.split('/')
    const owner = parts[3]
    const repo = parts[4]

    setTemplateInfo({
      name: repo,
      description: 'Loading template information...',
      owner: owner
    })

    // Try to fetch template metadata from our API
    try {
      const token = localStorage.getItem('access_token')
      const response = await api.get('/templates/metadata', {
        params: { template_url: url },
        headers: { Authorization: `Bearer ${token}` }
      })

      if (response.data) {
        setTemplateMetadata(response.data)
        setTemplateInfo(prev => prev ? {
          ...prev,
          description: response.data.metadata.description || 'Template ready'
        } : null)

        // Initialize deployConfig with any defaults from parameters
        const defaultValues: Record<string, any> = {}
        response.data.parameters.forEach((param: any) => {
          if (param.default !== undefined && param.default !== null) {
            defaultValues[param.name] = param.default
          }
        })

        setDeployConfig(prev => ({
          project_name: '',
          project_description: '',
          ...defaultValues,
          // Preserve fixed name set by selectTemplate for components
          ...(prev.project_name ? { project_name: prev.project_name } : {}),
        }))
      }
    } catch (e) {
      console.error('Failed to fetch template metadata:', e)
      // No template.yaml found - this is an error
      setTemplateInfo(prev => prev ? {
        ...prev,
        description: 'Invalid template - missing template.yaml'
      } : null)
      setTemplateMetadata(null)
    } finally {
      setLoadingMetadata(false)
      isLoadingRef.current = false
    }
  }, []) // No dependencies - function never changes

  // Fetch available templates from metadata
  useEffect(() => {
    const fetchTemplates = async () => {
      setLoadingTemplates(true)
      try {
        const token = localStorage.getItem('access_token')
        const response = await api.get('/templates/list', {
          headers: { Authorization: `Bearer ${token}` }
        })

        if (response.data && response.data.templates) {
          setAvailableTemplates(response.data.templates)
        }
      } catch (error) {
        console.error('Failed to fetch available templates:', error)
      } finally {
        setLoadingTemplates(false)
      }
    }

    fetchTemplates()
  }, [templatesVersion])

  // Fetch deployed apps
  const fetchDeployedApps = useCallback(async () => {
    setLoadingApps(true)
    try {
      const token = localStorage.getItem('access_token')
      const response = await api.get('/templates/apps', {
        headers: { Authorization: `Bearer ${token}` }
      })
      if (response.data?.apps) {
        setDeployedApps(response.data.apps)
      }
    } catch (error) {
      console.error('Failed to fetch deployed apps:', error)
    } finally {
      setLoadingApps(false)
    }
  }, [])

  useEffect(() => {
    fetchDeployedApps()
  }, [fetchDeployedApps])

  const openDeleteDialog = (app: DeployedApp) => {
    setDeleteApp(app)
    setDeleteConfirmName('')
    setDeleteRepository(false)
    setDeleteDatabases(false)
    setDeleteReport(null)
    setDeleteError(null)
  }

  const closeDeleteDialog = () => {
    if (isDeletingApp) return
    setDeleteApp(null)
  }

  const handleDeleteApp = async () => {
    if (!deleteApp || deleteConfirmName !== deleteApp.name) return
    setIsDeletingApp(true)
    setDeleteError(null)
    try {
      const response = await api.delete(`/templates/apps/${encodeURIComponent(deleteApp.name)}`, {
        params: { delete_repository: deleteRepository, delete_databases: deleteDatabases },
        timeout: DELETE_APP_TIMEOUT_MS,
      })
      setDeleteReport(response.data)
      fetchDeployedApps()
    } catch (error: any) {
      setDeleteError(error.response?.data?.detail || error.message)
    } finally {
      setIsDeletingApp(false)
    }
  }

  // Open publish dialog for an app
  const openPublishDialog = (app: DeployedApp) => {
    setPublishApp(app)
    setPublishTemplateName(app.name)
    setPublishDescription(app.description || '')
    setPublishTags('')
    setPublishPrivate(true)
    setPublishResult(null)
    setShowPublishDialog(true)
  }

  // Handle publish
  const handlePublish = async () => {
    if (!publishApp || !publishTemplateName) return
    setIsPublishing(true)
    setPublishResult(null)

    try {
      const token = localStorage.getItem('access_token')
      const response = await api.post('/templates/publish', {
        app_name: publishApp.name,
        template_name: publishTemplateName,
        description: publishDescription,
        tags: publishTags.split(',').map(t => t.trim()).filter(Boolean),
        private: publishPrivate,
      }, {
        headers: { Authorization: `Bearer ${token}` }
      })

      setPublishResult({
        status: 'success',
        repo_url: response.data.repo_url,
        message: response.data.message,
      })

      // Refresh template list since a new one was published
      const templatesResponse = await api.get('/templates/list', {
        headers: { Authorization: `Bearer ${token}` }
      })
      if (templatesResponse.data?.templates) {
        setAvailableTemplates(templatesResponse.data.templates)
      }
    } catch (error: any) {
      setPublishResult({
        status: 'error',
        message: error.response?.data?.detail || error.message,
      })
    } finally {
      setIsPublishing(false)
    }
  }

  // Check for deploy parameter on mount
  useEffect(() => {
    const deployUrl = searchParams.get('deploy')
    if (deployUrl && isValidUrl(deployUrl)) {
      // Clear query parameter to prevent re-triggering
      setSearchParams({}, { replace: true })
      // Load template with URL from query param
      loadTemplate(deployUrl)
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []) // Only run once on mount, loadTemplate is stable

  // Select a template from the gallery
  const selectTemplate = (url: string) => {
    if (!isValidUrl(url)) {
      console.error('Invalid template URL:', url)
      return
    }
    const template = availableTemplates.find(t => t.url === url)
    if (template?.deployment_type === 'component' && template.fixed_name) {
      setDeployConfig(prev => ({ ...prev, project_name: template.fixed_name! }))
    }
    loadTemplate(url)
  }

  // Cancel deployment
  const cancelDeploy = () => {
    setShowDeployForm(false)
    setTemplateUrl('')
    setTemplateInfo(null)
    setTemplateMetadata(null)
    setLoadingMetadata(false)
    setDeploymentFailed(false)
    setDeployConfig({
      project_name: '',
      project_description: ''
    })
  }

  // Handle deployment completion
  const handleDeploymentComplete = (result: any) => {
    setIsDeploying(false)

    if (result.status === 'success') {
      console.log('Deployment completed successfully')
    } else if (result.status === 'error') {
      setDeploymentFailed(true)
      console.error('Deployment failed:', result.message)
    }
  }

  // Deploy the template
  const handleDeployTemplate = async () => {
    if (!isValidConfig || isDeploying) return

    setIsDeploying(true)
    setDeploymentFailed(false)

    try {
      // Deploy template asynchronously
      const response = await api.post('/templates/deploy-async', {
        template_url: templateUrl,
        template_name: deployConfig.project_name,
        variables: {
          ...deployConfig,
          domain_name: domainName,
          author_name: 'Thinkube User',
          author_email: `user@${domainName}`
        }
      })

      // Check if there's a conflict that requires confirmation
      if (response.data.status === 'conflict' && response.data.requires_confirmation) {
        setIsDeploying(false)

        // Show confirmation dialog
        const confirmed = confirm(
          `${response.data.message}\n\nDo you want to overwrite the existing application?`
        )

        if (confirmed) {
          // Retry with overwrite flag
          setIsDeploying(true)
          const retryResponse = await api.post('/templates/deploy-async', {
            template_url: templateUrl,
            template_name: deployConfig.project_name,
            variables: {
              ...deployConfig,
              domain_name: domainName,
              author_name: 'Thinkube User',
              author_email: `user@${domainName}`,
              _overwrite_confirmed: true
            }
          })

          setDeploymentId(retryResponse.data.deployment_id)
          setShowDeployForm(false)

          // Start PlaybookExecutor with WebSocket URL
          if (retryResponse.data.websocket_url) {
            playbookExecutorRef.current?.startExecution(`/api/v1${retryResponse.data.websocket_url}`)
          } else {
            playbookExecutorRef.current?.startExecution(`/api/v1/ws/deployment/${retryResponse.data.deployment_id}`)
          }
        } else {
          // User cancelled
          console.log('Deployment cancelled by user')
        }
        return
      }

      setDeploymentId(response.data.deployment_id)
      setShowDeployForm(false)

      // Start PlaybookExecutor with WebSocket URL
      if (response.data.websocket_url) {
        playbookExecutorRef.current?.startExecution(`/api/v1${response.data.websocket_url}`)
      } else {
        playbookExecutorRef.current?.startExecution(`/api/v1/ws/deployment/${response.data.deployment_id}`)
      }

    } catch (error: any) {
      console.error('Failed to deploy template:', error)
      alert(`Failed to deploy template: ${error.response?.data?.detail || error.message}`)
      setIsDeploying(false)
    }
  }

  return (
    <TkPageWrapper description="Deploy pre-configured application templates to your Thinkube cluster">

      {/* Template Deployment Dialog */}
      <TkDialogRoot open={showDeployForm} onOpenChange={(open) => { if (!open) cancelDeploy() }}>
        <TkDialogContent className="max-w-lg max-h-[90vh] overflow-y-auto">
          <TkDialogHeader>
            <TkDialogTitle>{isComponent ? 'Deploy Component' : 'Deploy Template'}</TkDialogTitle>
          </TkDialogHeader>

          <div className="space-y-4">
            {/* Template Info */}
            {templateInfo && (
              <TkInfoAlert title={templateInfo.name}>
                <p>{templateInfo.description}</p>
                <a
                  href={templateUrl}
                  target="_blank"
                  rel="noopener noreferrer"
                  className="text-primary text-sm hover:underline"
                >
                  {templateUrl}
                </a>
              </TkInfoAlert>
            )}

            {/* Loading template metadata */}
            {loadingMetadata && (
              <div className="flex items-center justify-center py-12">
                <div className="text-center">
                  <Loader2 className="h-8 w-8 animate-spin text-primary mx-auto mb-4" />
                  <p>Loading template configuration...</p>
                </div>
              </div>
            )}

            {/* Component with no parameters: streamlined confirmation */}
            {!loadingMetadata && templateMetadata && isComponent && templateMetadata.parameters.length === 0 && (
              <p className="text-sm text-muted-foreground">
                This will deploy the <strong>{deployConfig.project_name}</strong> component to your cluster.
              </p>
            )}

            {/* App/knative or component with parameters: full form */}
            {!loadingMetadata && templateMetadata && (!isComponent || templateMetadata.parameters.length > 0) && (
              <TemplateParameterForm
                parameters={templateMetadata.parameters}
                modelValue={deployConfig}
                onUpdate={setDeployConfig}
                readOnlyName={isComponent}
              />
            )}

            {/* No template.yaml found */}
            {!loadingMetadata && !templateMetadata && (
              <TkErrorAlert title="Invalid Template">
                <p>This template does not have a template.yaml file.</p>
                <p>All Thinkube templates must include a template.yaml manifest file.</p>
              </TkErrorAlert>
            )}
          </div>

          <TkDialogFooter>
            <TkButton
              intent="ghost"
              onClick={cancelDeploy}
            >
              Cancel
            </TkButton>
            <TkButton
              disabled={!isValidConfig || isDeploying}
              onClick={handleDeployTemplate}
            >
              {isDeploying && (
                <Loader2 className="h-4 w-4 animate-spin mr-2" />
              )}
              {isDeploying ? 'Deploying...' : isComponent ? 'Deploy Component' : 'Deploy Template'}
            </TkButton>
          </TkDialogFooter>
        </TkDialogContent>
      </TkDialogRoot>

      {/* Playbook Executor */}
      <PlaybookExecutor
        ref={playbookExecutorRef}
        title={`Deploying ${deployConfig.project_name}`}
        successMessage={`Deployment complete! Your application will be available at https://${deployConfig.project_name}.${domainName}`}
        onComplete={handleDeploymentComplete}
      />

      <NewKnativeServiceDialog
        open={showNewKnative}
        onOpenChange={setShowNewKnative}
        onCreated={() => setTemplatesVersion(v => v + 1)}
      />

      {/* New Knative service */}
      <TkCard className="mb-8">
        <TkCardHeader>
          <TkCardTitle>New Knative service</TkCardTitle>
        </TkCardHeader>
        <TkCardContent>
          <p>Create a Knative service template in a new GitHub repository, ready to deploy.</p>
        </TkCardContent>
        <TkCardFooter className="flex justify-end">
          <TkButton onClick={() => setShowNewKnative(true)}>New Knative service</TkButton>
        </TkCardFooter>
      </TkCard>

      {/* Manual Template URL */}
      <TkCard className="mb-8">
        <TkCardHeader>
          <TkCardTitle>Deploy from GitHub</TkCardTitle>
        </TkCardHeader>
        <TkCardContent>
          <p className="mb-4">Enter a GitHub repository URL to deploy a template</p>

          <div className="space-y-2">
            <label
              htmlFor="template-url"
              className="text-sm font-medium"
            >
              Template Repository URL
            </label>
            <TkInput
              id="template-url"
              value={manualTemplateUrl}
              onChange={(e) => setManualTemplateUrl(e.target.value)}
              type="url"
              placeholder="https://github.com/thinkube/tkt-webapp-vue-fastapi"
            />
          </div>
        </TkCardContent>
        <TkCardFooter className="flex justify-end">
          <TkButton
            disabled={!isValidUrl(manualTemplateUrl)}
            onClick={() => loadTemplate(manualTemplateUrl)}
          >
            Load Template
          </TkButton>
        </TkCardFooter>
      </TkCard>

      {/* Your Deployed Apps */}
      {deployedApps.length > 0 && (
        <div className="mb-8">
          <h2 className="text-2xl font-bold mb-4">
            Your Apps
          </h2>
          <p className="text-sm opacity-70 mb-4">
            Publish a deployed app as a reusable template to your GitHub organization.
          </p>

          <div className={CARD_GRID}>
            {deployedApps.map((app) => (
              <AppCard
                key={app.name}
                state="available"
                statusLabel="Deployed"
                srDescription={`${deploymentTypeLabel(app.deployment_type)}.`}
                label={deploymentTypeLabel(app.deployment_type)}
                icon={TEMPLATE_ICON}
                name={app.name}
                subtitle={app.description}
                tooltip={app.description && <p>{app.description}</p>}
                actions={
                  <TkButton
                    size="sm"
                    intent="secondary"
                    className="h-7 px-2.5 text-xs"
                    onClick={() => openPublishDialog(app)}
                  >
                    <Upload className="h-3.5 w-3.5" />
                    Publish as template
                  </TkButton>
                }
                corner={
                  <TkTooltip content="Delete app">
                    <TkButton
                      intent="ghost"
                      size="icon"
                      className="h-8 w-8"
                      aria-label={`Delete ${app.name}`}
                      onClick={() => openDeleteDialog(app)}
                    >
                      <Trash2 className="h-4 w-4" />
                    </TkButton>
                  </TkTooltip>
                }
              />
            ))}
          </div>
        </div>
      )}

      {/* Delete App Dialog */}
      <TkDialogRoot open={!!deleteApp} onOpenChange={(open) => { if (!open) closeDeleteDialog() }}>
        <TkDialogContent className="max-w-lg max-h-[90vh] overflow-y-auto">
          <TkDialogHeader>
            <TkDialogTitle>Delete {deleteApp?.name}</TkDialogTitle>
          </TkDialogHeader>

          {deleteReport ? (
            <div className="space-y-4 text-sm">
              {deleteReport.status === 'deleted' ? (
                <TkSuccessAlert title="Deleted">
                  <p>{deleteReport.message}</p>
                </TkSuccessAlert>
              ) : (
                <TkWarningAlert title="Not fully deleted">
                  <p>Some parts could not be removed. Delete the app again to retry them.</p>
                  <ul className="list-disc pl-5 mt-2">
                    {deleteReport.not_removed.map((item) => <li key={item}>{item}</li>)}
                  </ul>
                </TkWarningAlert>
              )}
              <ul className="space-y-1">
                {deleteReport.steps.map((s) => (
                  <li key={s.step} className="flex flex-col">
                    <span className="font-medium break-all">{s.step}</span>
                    <span className={`break-all ${s.result.startsWith('failed') ? 'text-destructive' : 'text-muted-foreground'}`}>
                      {s.result}
                    </span>
                  </li>
                ))}
              </ul>
            </div>
          ) : deleteApp && (
            <div className="space-y-4 text-sm">
              <p>
                This removes the app from the cluster: its Argo CD application, namespace, builds,
                images in Harbor, Keycloak client, build artifacts, its records in Thinkube Control and
                the checkout <span className="font-mono break-all">{deleteApp.path}</span>.
              </p>
              <div className="flex items-center gap-2">
                <TkCheckbox
                  id="delete-repository"
                  checked={deleteRepository}
                  onCheckedChange={(checked) => setDeleteRepository(checked === true)}
                  disabled={isDeletingApp}
                />
                <TkLabel htmlFor="delete-repository" className="font-normal cursor-pointer">
                  Also delete the Gitea repository (code and history)
                </TkLabel>
              </div>
              <div className="flex items-center gap-2">
                <TkCheckbox
                  id="delete-databases"
                  checked={deleteDatabases}
                  onCheckedChange={(checked) => setDeleteDatabases(checked === true)}
                  disabled={isDeletingApp}
                />
                <TkLabel htmlFor="delete-databases" className="font-normal cursor-pointer">
                  Also delete the databases
                </TkLabel>
              </div>
              <div className="space-y-2">
                <TkLabel htmlFor="delete-confirm-name">
                  Type <span className="font-mono">{deleteApp.name}</span> to confirm
                </TkLabel>
                <TkInput
                  id="delete-confirm-name"
                  value={deleteConfirmName}
                  onChange={(e) => setDeleteConfirmName(e.target.value)}
                  autoComplete="off"
                  disabled={isDeletingApp}
                />
              </div>
              {deleteError && (
                <TkErrorAlert title="Delete refused">
                  <p>{deleteError}</p>
                </TkErrorAlert>
              )}
            </div>
          )}

          <TkDialogFooter>
            <TkButton intent="ghost" onClick={closeDeleteDialog} disabled={isDeletingApp}>
              {deleteReport ? 'Close' : 'Cancel'}
            </TkButton>
            {!deleteReport && (
              <TkButton
                intent="danger"
                disabled={!deleteApp || deleteConfirmName !== deleteApp.name || isDeletingApp}
                onClick={handleDeleteApp}
                className="gap-2"
              >
                {isDeletingApp ? <Loader2 className="h-4 w-4 animate-spin" /> : <Trash2 className="h-4 w-4" />}
                {isDeletingApp ? 'Deleting...' : 'Delete'}
              </TkButton>
            )}
          </TkDialogFooter>
        </TkDialogContent>
      </TkDialogRoot>

      {/* Publish Dialog */}
      <TkDialogRoot open={showPublishDialog} onOpenChange={setShowPublishDialog}>
        <TkDialogContent className="max-w-lg">
          <TkDialogHeader>
            <TkDialogTitle>Publish as Template</TkDialogTitle>
          </TkDialogHeader>

          <div className="space-y-4 py-4">
            {publishResult?.status === 'success' ? (
              <TkSuccessAlert title="Published">
                <p>{publishResult.message}</p>
                {publishResult.repo_url && (
                  <a
                    href={publishResult.repo_url}
                    target="_blank"
                    rel="noopener noreferrer"
                    className="inline-flex items-center gap-1 text-primary hover:underline mt-2"
                  >
                    View on GitHub <ExternalLink className="h-3 w-3" />
                  </a>
                )}
              </TkSuccessAlert>
            ) : publishResult?.status === 'error' ? (
              <TkErrorAlert title="Publish Failed">
                <p>{publishResult.message}</p>
              </TkErrorAlert>
            ) : null}

            <div className="space-y-2">
              <label className="text-sm font-medium">Source App</label>
              <TkInput value={publishApp?.name || ''} disabled />
            </div>

            <div className="space-y-2">
              <label className="text-sm font-medium">Template Name</label>
              <TkInput
                value={publishTemplateName}
                onChange={(e) => setPublishTemplateName(e.target.value)}
                placeholder="my-template"
                disabled={isPublishing || publishResult?.status === 'success'}
              />
              <p className="text-xs opacity-60">
                GitHub repository name. Use lowercase with hyphens.
              </p>
            </div>

            <div className="space-y-2">
              <label className="text-sm font-medium">Description</label>
              <TkInput
                value={publishDescription}
                onChange={(e) => setPublishDescription(e.target.value)}
                placeholder="A brief description of what this template does"
                disabled={isPublishing || publishResult?.status === 'success'}
              />
            </div>

            <div className="space-y-2">
              <label className="text-sm font-medium">Tags</label>
              <TkInput
                value={publishTags}
                onChange={(e) => setPublishTags(e.target.value)}
                placeholder="webapp, ai, custom (comma-separated)"
                disabled={isPublishing || publishResult?.status === 'success'}
              />
            </div>

            <div className="flex items-center gap-2">
              <input
                type="checkbox"
                id="publish-private"
                checked={publishPrivate}
                onChange={(e) => setPublishPrivate(e.target.checked)}
                disabled={isPublishing || publishResult?.status === 'success'}
                className="rounded"
              />
              <label htmlFor="publish-private" className="text-sm">
                Private repository
              </label>
            </div>
          </div>

          <TkDialogFooter>
            <TkButton
              intent="ghost"
              onClick={() => setShowPublishDialog(false)}
            >
              {publishResult?.status === 'success' ? 'Close' : 'Cancel'}
            </TkButton>
            {publishResult?.status !== 'success' && (
              <TkButton
                disabled={!publishTemplateName || isPublishing}
                onClick={handlePublish}
              >
                {isPublishing && <Loader2 className="h-4 w-4 animate-spin mr-2" />}
                {isPublishing ? 'Publishing...' : 'Publish'}
              </TkButton>
            )}
          </TkDialogFooter>
        </TkDialogContent>
      </TkDialogRoot>

      {/* Available Templates */}
      <div className="mb-4">
        <h2 className="text-2xl font-bold mb-4">
          Available Templates
        </h2>

        {loadingTemplates && (
          <div className="flex items-center justify-center py-12">
            <div className="text-center">
              <Loader2 className="h-8 w-8 animate-spin text-primary mx-auto mb-4" />
              <p>Loading templates...</p>
            </div>
          </div>
        )}

        {!loadingTemplates && availableTemplates.length === 0 && (
          <TkInfoAlert title="No Templates Available">
            <p>No application templates found in the metadata repository.</p>
          </TkInfoAlert>
        )}

        {!loadingTemplates && availableTemplates.length > 0 && (
          <div className={CARD_GRID}>
            {availableTemplates.map((template) => {
              const typeLabel = deploymentTypeLabel(template.deployment_type)
              // The label names the type, and marks templates from the user's own metadata.
              const label = template.source === 'user' ? `${typeLabel} · yours` : typeLabel
              return (
                <AppCard
                  key={template.name}
                  state="available"
                  statusLabel="Available"
                  srDescription={`${label}.`}
                  label={label}
                  version={template.version?.replace(/^v/, '')}
                  icon={TEMPLATE_ICON}
                  name={template.name.replace('tkt-', '').replace(/-/g, ' ').replace(/\b\w/g, l => l.toUpperCase())}
                  subtitle={template.description}
                  tooltip={
                    <>
                      <p>{template.description}</p>
                      <p>From {template.org}</p>
                    </>
                  }
                  actions={
                    <TkButton
                      size="sm"
                      className="h-7 px-2.5 text-xs"
                      onClick={() => selectTemplate(template.url)}
                    >
                      Deploy
                    </TkButton>
                  }
                />
              )
            })}
          </div>
        )}
      </div>
    </TkPageWrapper>
  )
}
