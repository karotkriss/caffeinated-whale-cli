import { reactive } from 'vue'
import { toast } from 'frappe-ui'
import { createJob } from './jobs'
import { trackJob } from './job-toasts'
import { ensureRunning } from './start-gate'
import { JOB_LABEL } from './jobs'
import { refuseBelow } from './session'
import { hostRefusal } from './dialog'
import { onHost } from './hosts'

export const jobDialog = reactive({
  open: false,
  verb: null,
  context: {},
  values: {},
  step: 0,
  running: false,
  error: null,
})

const titles = {
  init: 'Create an instance',
  'apps-install': 'Install apps',
  'apps-update': 'Update apps',
  backup: 'Back up site',
  migrate: 'Migrate site',
  'run-tests': 'Run tests',
  build: 'Build assets',
  'setup-wizard': 'Complete setup wizard',
  'self-update': 'Update cwcli',
}
// The dialog's title names the machine the job runs on when it is not this one.
export const jobDialogTitle = () => (titles[jobDialog.verb] || 'Start job') + onHost(jobDialog.context.host)

const defaults = {
  init: {
    project: '',
    bench_name: 'frappe-bench',
    site_name: '',
    port: 8000,
    version: '16',
    bench_parent: '/workspace',
    frappe_url: '',
    install_erpnext: true,
    start: true,
    reuse_bench: '',
    admin_password: '',
    db_root_password: '',
  },
  'apps-install': { apps: '', sites: '', branch: '', fetch_only: false , backup_first: false },
  'apps-update': {
    apps: '',
    sites: '',
    build: true,
    clear_cache: false,
    clear_website_cache: false,
    skip_maintenance: false,
    skip_requirements: false,
    force: false,
    fix_branches: false,
    no_backup: false,
  },
  backup: { with_files: true, store: true, reason: 'manual', note: '' },
  migrate: { backup_first: false },
  'run-tests': { app: '', module: '' },
  build: { app: '' },
  'setup-wizard': { country: 'United States', currency: 'USD', timezone: 'UTC', language: 'English' },
  'self-update': { no_cache: false },
}

export function openJob(verb, context = {}) {
  if (refuseBelow()) return
  const refused = hostRefusal(context.host)
  if (refused) {
    toast.error(refused.reason, { description: refused.detail })
    return
  }
  jobDialog.verb = verb
  jobDialog.context = { host: null, ...context }
  jobDialog.values = { ...(defaults[verb] || {}), ...(context.args || {}) }
  if (verb === 'init') {
    const reuse = context.args?.reuse_bench
    jobDialog.values.reuse_bench = reuse === true ? 'reuse' : reuse === false ? 'refuse' : ''
    jobDialog.values.frappe_url = jobDialog.values.frappe_url || ''
    jobDialog.values.project = context.project || jobDialog.values.project
    if (!jobDialog.values.site_name && context.project) jobDialog.values.site_name = `${context.project}.localhost`
  }
  jobDialog.step = 0
  jobDialog.error = null
  jobDialog.open = true
}

const split = (value) => String(value || '').split(',').map((item) => item.trim()).filter(Boolean)

function spec() {
  const verb = jobDialog.verb
  const value = jobDialog.values
  const context = jobDialog.context
  if (verb === 'init') {
    return {
      verb,
      target: { project: value.project.trim() },
      args: {
        bench_name: value.bench_name.trim(),
        site_name: value.site_name.trim(),
        port: Number(value.port),
        version: value.version.trim(),
        bench_parent: value.bench_parent.trim(),
        frappe_url: value.frappe_url.trim() || null,
        install_erpnext: value.install_erpnext,
        start: value.start,
        reuse_bench: value.reuse_bench === '' ? null : value.reuse_bench === 'reuse',
        auto_start: value.auto_start === true && value.project.trim() === context.project,
      },
      secrets: { admin_password: value.admin_password, db_root_password: value.db_root_password },
    }
  }
  const target = {
    project: context.project,
    ...(context.bench != null ? { bench: String(context.bench) } : {}),
    ...(context.site ? { site: context.site } : {}),
  }
  if (verb === 'run-tests') target.app = value.app.trim()
  if (verb === 'apps-install') return { verb, target, args: { apps: split(value.apps), sites: split(value.sites), branch: value.branch.trim() || null, fetch_only: value.fetch_only } }
  if (verb === 'apps-update') return { verb, target, args: { apps: split(value.apps), sites: split(value.sites), build: value.build, clear_cache: value.clear_cache, clear_website_cache: value.clear_website_cache, skip_maintenance: value.skip_maintenance, skip_requirements: value.skip_requirements, force: value.force, fix_branches: value.fix_branches, no_backup: value.no_backup } }
  if (verb === 'run-tests') return { verb, target, args: { module: value.module.trim() || null } }
  if (verb === 'build') return { verb, target: { ...target, ...(value.app.trim() ? { app: value.app.trim() } : {}) }, args: {} }
  return { verb, target, args: { ...value } }
}

export async function submitJob() {
  const verb = jobDialog.verb
  const { project, bench = null, benchName = null, host = null } = jobDialog.context
  if (!['init', 'self-update'].includes(verb) && !(await ensureRunning(project, JOB_LABEL[verb], { bench, benchLabel: benchName, host }))) return null
  jobDialog.running = true
  jobDialog.error = null
  try {
    // A job opened for a remote instance runs on that host, through the hub's forward.
    const record = await createJob(spec(), host)
    jobDialog.open = false
    trackJob(record.id, host)
    return record
  } catch (error) {
    jobDialog.error = error
    return null
  } finally {
    jobDialog.running = false
  }
}
