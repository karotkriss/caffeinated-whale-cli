<script setup>
import { computed, ref, watch } from 'vue'
import { Alert, Button, Checkbox, Combobox, Dialog, ErrorMessage, FormControl, Select } from 'frappe-ui'
import { apiBase, getJson } from '../data/api'
import { apps as catalogApps } from '../data/catalog'
import { detailOf, loadDetail } from '../data/fleet'
import { appsOnBench, repoForAppInput, useGitRefs } from '../data/git-refs'
import { jobDialog, jobDialogTitle, submitJob } from '../data/job-dialog'
import { forceConfirmTarget, forceConfirmed } from '../data/force-confirm'
import { onHost } from '../data/hosts'
import { can } from '../data/session'

const descriptions = {
  'apps-install': 'Fetches each app, installs it on the selected sites, then verifies the serving bench.',
  'apps-update': 'Runs the same preflight and update path as the CLI. Findings appear in the job before any reset.',
  backup: 'Backs the site up into cwcli\'s store outside the instance: database, files and config, verified at creation.',
  migrate: 'Applies pending schema patches under maintenance mode. A failed patch is not transactional.',
  'run-tests': 'Runs app test code against the named site. Tests can create, change, and delete data.',
  build: 'Compiles the bench assets, optionally for one app.',
  'setup-wizard': 'Completes Frappe setup for this site with the selected locale defaults.',
  'self-update': 'Updates this cwcli install. The local daemon restarts and this tab reloads when the protocol changes.',
}

const v = computed(() => jobDialog.values)
const isInit = computed(() => jobDialog.verb === 'init')
const title = computed(jobDialogTitle)
const typed = ref('')
watch(() => jobDialog.open, () => (typed.value = ''))
const remoteCatalog = ref({ host: null, apps: [] })
watch(
  () => [jobDialog.open, jobDialog.verb, jobDialog.context.host],
  async ([open, verb, host]) => {
    if (!open || verb !== 'apps-install') return
    loadDetail(jobDialog.context.project, { force: true, host })
    if (!host) return
    remoteCatalog.value = { host, apps: [] }
    try {
      const data = await getJson(`${apiBase(host)}/apps`)
      if (jobDialog.open && jobDialog.context.host === host) remoteCatalog.value = { host, apps: data.apps || [] }
    } catch {
      // A catalog failure only removes suggestions; the free-text field still works.
    }
  },
)
const installBench = computed(() => detailOf(jobDialog.context.project, jobDialog.context.host)?.data?.benches?.find((bench) => String(bench.index) === String(jobDialog.context.bench)))
const installCatalog = computed(() => (jobDialog.context.host ? (remoteCatalog.value.host === jobDialog.context.host ? remoteCatalog.value.apps : []) : catalogApps.value))
const installRepo = computed(() => repoForAppInput(v.value.apps, installCatalog.value))
const setInstallRef = (query) => (v.value.branch = query || '')
const installHeld = computed(() => jobDialog.verb === 'apps-install' && appsOnBench(v.value.apps, installBench.value))
watch(installHeld, (held) => {
  if (held) setInstallRef('')
})
const { refs: installRefs, options: installRefOptions, emptyText: installRefEmptyText } = useGitRefs(
  installRepo,
  setInstallRef,
  { active: () => jobDialog.open && jobDialog.verb === 'apps-install' && !installHeld.value, host: () => jobDialog.context.host, delay: 350 },
)
const forceTarget = computed(() => (jobDialog.verb === 'apps-update' ? forceConfirmTarget(v.value, jobDialog.context) : ''))
const canContinue = computed(() => {
  if (['apps-update', 'apps-install'].includes(jobDialog.verb) && !String(v.value.apps || '').trim()) return false
  if (!isInit.value) return jobDialog.verb !== 'apps-update' || forceConfirmed(v.value, jobDialog.context, typed.value)
  if (jobDialog.step === 0) return !!v.value.project?.trim() && !!v.value.bench_name?.trim() && !!v.value.site_name?.trim() && Number(v.value.port) > 0
  if (jobDialog.step === 1) return !!v.value.version?.trim() && !!v.value.bench_parent?.trim()
  return !!v.value.admin_password
})
const error = computed(() => jobDialog.error ? `${jobDialog.error.message}${jobDialog.error.hint ? ` ${jobDialog.error.hint}` : ''}` : null)

function next() {
  if (jobDialog.step < 2) jobDialog.step += 1
}
</script>

<template>
  <Dialog v-model:open="jobDialog.open" :title="title" size="xl">
    <div class="space-y-5">
      <template v-if="isInit">
        <div class="flex items-center gap-2 text-sm text-ink-gray-5">
          <template v-for="(label, index) in ['Instance', 'Versions', 'Secrets']" :key="label">
            <span class="flex size-6 items-center justify-center rounded-full" :class="index === jobDialog.step ? 'bg-surface-gray-10 text-ink-base' : index < jobDialog.step ? 'bg-surface-green-2 text-ink-green-7' : 'bg-surface-gray-2 text-ink-gray-5'">{{ index + 1 }}</span>
            <span :class="index === jobDialog.step ? 'text-ink-gray-8' : ''">{{ label }}</span>
            <span v-if="index < 2" class="h-px flex-1 bg-outline-gray-2" />
          </template>
        </div>

        <div v-if="jobDialog.step === 0" class="grid gap-4 sm:grid-cols-2">
          <FormControl v-model="v.project" label="Instance name" placeholder="my-instance" autocomplete="off" />
          <FormControl v-model="v.port" label="First web port" type="number" />
          <FormControl v-model="v.bench_name" label="Bench name" autocomplete="off" />
          <FormControl v-model="v.site_name" label="Site name" autocomplete="off" />
        </div>
        <div v-else-if="jobDialog.step === 1" class="grid gap-4 sm:grid-cols-2">
          <FormControl v-model="v.version" label="Frappe version" placeholder="16 or 16.3.0" autocomplete="off" />
          <FormControl v-model="v.bench_parent" label="Bench parent" autocomplete="off" />
          <FormControl v-model="v.frappe_url" class="sm:col-span-2" label="Frappe repository (optional)" placeholder="https://github.com/frappe/frappe" autocomplete="off" />
          <Checkbox v-model="v.install_erpnext" label="Install ERPNext" />
          <Checkbox v-model="v.start" label="Start the instance when ready" />
        </div>
        <div v-else class="space-y-4">
          <Alert theme="gray" title="Passwords are never written to the job record" description="They pass directly to the detached worker environment and are removed as soon as the worker starts. The daemon keeps them in memory only, so a failed job can be retried; stopping the daemon forgets them." />
          <div class="grid gap-4 sm:grid-cols-2">
            <FormControl v-model="v.admin_password" label="Administrator password" type="password" autocomplete="new-password" />
            <FormControl v-model="v.db_root_password" label="Database root password" type="password" autocomplete="new-password" placeholder="blank uses the instance's saved password, else 123" description="A new instance's MariaDB is created with it, and cwcli remembers it for later commands." />
            <FormControl
              v-model="v.reuse_bench"
              class="sm:col-span-2"
              label="If the bench already exists"
              type="select"
              :options="[
                { label: 'Ask before reusing', value: '' },
                { label: 'Reuse it', value: 'reuse' },
                { label: 'Refuse', value: 'refuse' },
              ]"
            />
          </div>
        </div>
      </template>

      <template v-else>
        <p class="text-p-base text-ink-gray-6">{{ descriptions[jobDialog.verb] }}</p>

        <div v-if="jobDialog.verb === 'apps-install'" class="grid gap-4 sm:grid-cols-2">
          <FormControl v-model="v.apps" class="sm:col-span-2" label="Apps" placeholder="payments, https://github.com/acme/custom-app" />
          <FormControl v-model="v.sites" label="Sites (optional)" placeholder="site.localhost" />
          <Combobox v-if="!installHeld" :model-value="v.branch" label="Branch (optional)" placeholder="develop" :options="installRefOptions" :loading="installRefs.loading" :empty-text="installRefEmptyText" spellcheck="false" @update:model-value="setInstallRef" @update:query="setInstallRef" />
          <Checkbox v-model="v.fetch_only" label="Fetch only; do not install on sites" />
          <Checkbox v-model="v.backup_first" label="Back up the sites first (a verified set per site; a failed one stops the install)" />
        </div>

        <div v-else-if="jobDialog.verb === 'apps-update'" class="space-y-4">
          <div class="grid gap-4 sm:grid-cols-2">
            <FormControl v-model="v.apps" label="Apps (optional)" placeholder="frappe, erpnext" />
            <FormControl v-model="v.sites" label="Sites (optional)" placeholder="site.localhost" />
          </div>
          <div class="grid gap-3 sm:grid-cols-2">
            <Checkbox v-model="v.build" label="Build assets" />
            <Checkbox v-model="v.clear_cache" label="Clear cache" />
            <Checkbox v-model="v.clear_website_cache" label="Clear website cache" />
            <Checkbox v-model="v.skip_maintenance" label="Skip maintenance mode" />
            <Checkbox v-model="v.skip_requirements" label="Skip reinstalling Python requirements before migrating" />
            <Checkbox v-if="can('admin')" v-model="v.force" label="Force: discard uncommitted and unpushed app work, re-own app repos" />
            <Checkbox v-model="v.fix_branches" label="Switch apps whose dependencies do not fit this bench to the matching version branch first" />
            <Checkbox v-if="can('admin')" v-model="v.no_backup" label="No backup: do not back up the sites before a frappe or erpnext update" />
          </div>
          <Alert theme="blue" title="Preflight runs first" description="Dirty trees, branch drift, and data-loss risks are collected and shown together. A blocker stops the update before any site is backed up. A frappe or erpnext update then backs up every site of the bench unless No backup is ticked. A frappe update refuses when an app has uncommitted or unpushed work unless Force is ticked, which discards that work permanently." />
          <FormControl v-if="forceTarget" v-model="typed" :label="`Type ${forceTarget} to confirm`" autocomplete="off" />
        </div>

        <div v-else-if="jobDialog.verb === 'backup'" class="space-y-3">
          <div class="grid gap-3 sm:grid-cols-2">
            <Select v-model="v.reason" label="Reason" :options="[{ label: 'Manual', value: 'manual' }, { label: 'Restore drill', value: 'drill' }]" />
            <FormControl v-model="v.note" label="Note (optional)" placeholder="e.g. before the pricing change" />
          </div>
          <Checkbox v-model="v.with_files" label="Include public and private files" />
          <p class="text-xs text-ink-gray-5">The set is copied out of the instance into cwcli's store, verified (dump complete, archives list, config parses), and the in-bench copies are removed once it verifies.</p>
        </div>

        <Checkbox v-else-if="jobDialog.verb === 'migrate'" v-model="v.backup_first" label="Back up the site first (a verified set; a failed one stops the migrate)" />
        <div v-else-if="jobDialog.verb === 'run-tests'" class="grid gap-4 sm:grid-cols-2">
          <FormControl v-model="v.app" label="App" placeholder="my_app" />
          <FormControl v-model="v.module" label="Test module (optional)" placeholder="my_app.tests.test_example" />
        </div>

        <FormControl v-else-if="jobDialog.verb === 'build'" v-model="v.app" label="App (optional)" placeholder="Build every app when blank" />

        <div v-else-if="jobDialog.verb === 'setup-wizard'" class="grid gap-4 sm:grid-cols-2">
          <FormControl v-model="v.country" label="Country" />
          <FormControl v-model="v.currency" label="Currency" />
          <FormControl v-model="v.timezone" label="Timezone" />
          <FormControl v-model="v.language" label="Language" />
        </div>

        <Checkbox v-else-if="jobDialog.verb === 'self-update'" v-model="v.no_cache" label="Check the package index now" />
      </template>

      <Alert v-if="jobDialog.context.host" theme="gray" :title="`Runs${onHost(jobDialog.context.host)}`" description="The job runs there, by that machine's own cwcli, through this hub." />
      <ErrorMessage :message="error" />
      <p class="text-p-sm text-ink-gray-5">The job continues if you close this tab. You can return to it from Jobs.</p>
    </div>

    <template #actions="{ close }">
      <div class="flex justify-between gap-2">
        <Button v-if="isInit && jobDialog.step" label="Back" @click="jobDialog.step -= 1" />
        <span v-else />
        <div class="flex gap-2">
          <Button label="Cancel" @click="close" />
          <Button v-if="isInit && jobDialog.step < 2" variant="solid" data-primary label="Continue" :disabled="!canContinue" @click="next" />
          <Button v-else variant="solid" data-primary label="Start job" :loading="jobDialog.running" :disabled="!canContinue" @click="submitJob" />
        </div>
      </div>
    </template>
  </Dialog>
</template>
