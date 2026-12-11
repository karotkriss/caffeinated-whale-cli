<script setup>
import { computed, onMounted, ref, watch } from 'vue'
import { useRoute } from 'vue-router'
import { Button, Dropdown, Badge, Tooltip, LoadingText, Alert } from 'frappe-ui'
import { List, ListHeader, ListHeaderCell, ListRows, ListRow, ListCell } from 'frappe-ui/list'
import CommandLine from '../components/CommandLine.vue'
import PageHero from '../components/PageHero.vue'
import AppNameCell from '../components/AppNameCell.vue'
import SiteLogsPane from '../components/SiteLogsPane.vue'
import SiteBackupsPane from '../components/SiteBackupsPane.vue'
import DevModeBadge from '../components/DevModeBadge.vue'
import StatusBadge from '../components/StatusBadge.vue'
import RemoteHostBadge from '../components/RemoteHostBadge.vue'
import MaintenanceAlert from '../components/MaintenanceAlert.vue'
import HealthReasons from '../components/HealthReasons.vue'
import { apiBase, getJson } from '../data/api'
import { jobList } from '../data/jobs'
import { catalogApp, catalogAppFor, sourceLabel, sourceIcon, hostIcon } from '../data/catalog'
import { appOpener } from '../data/app-panel'
import { instance as findInstance, loadDetail, benchName, parseApp, setFocus, getJsonUrl, instancePath, benchPath } from '../data/fleet'
import { openAction, menuOption, dangerGroup } from '../data/dialog'
import { maintenanceSites } from '../data/actions'
import { openJob } from '../data/job-dialog'
import { openTransfer } from '../data/transfer'
import { can } from '../data/session'
import { hostName } from '../data/hosts'
import { loadPublications, publicationAt, publicationsFor, settingsOwner } from '../data/publish'

const route = useRoute()
const { project, bench: index, site: siteName } = route.params
// A remote host's site: the same page, every read and action through the hub.
const host = route.params.host || null
const where = { project, host }
onMounted(() => { setFocus(project, host); if (host) loadPublications(host) })
const inst = computed(() => findInstance(project, host))
const detail = loadDetail(project, { host })
const bench = computed(() => detail.data?.benches.find((b) => String(b.index) === String(index)))
const site = computed(() => bench.value?.sites.find((s) => s.name === siteName))
const apps = computed(() => (site.value?.installed_apps || []).map(parseApp))
const health = computed(() => inst.value?.benches?.find((b) => String(b.index) === String(index)))
const running = computed(() => inst.value?.container_running)
const ctx = computed(() => ({ project, host, bench: String(index), benchName: bench.value ? benchName(bench.value) : index, site: siteName }))
const jobOption = (label, icon, verb) => ({ label, icon, onClick: () => openJob(verb, ctx.value) })
// Per-app menu: Remove app, the only verb that acts on one app of one site. frappe has
// no live entry: a site cannot exist without it (drop the site instead).
const appMenu = (name) => (name === 'frappe'
  ? [{ group: 'Danger zone', options: [{ label: 'Remove app (frappe cannot be removed)', icon: 'lucide-trash-2', disabled: true }] }]
  : [dangerGroup(['app.uninstall'], { ...ctx.value, app: name })])
// Clone and move are this machine's dialogs over its own backup store; a remote site keeps the rest.
const more = computed(() => [
  jobOption('Back up site', 'lucide-database-backup', 'backup'),
  ...(host ? [] : [{ label: 'Clone site…', icon: 'lucide-copy', onClick: () => openTransfer({ mode: 'clone', project, bench: String(index), sites: [siteName] }) }]),
  ...(!host && can('admin') ? [{ label: 'Move site…', icon: 'lucide-move', onClick: () => openTransfer({ mode: 'move', project, bench: String(index), sites: [siteName] }) }] : []),
  jobOption('Migrate site', 'lucide-database-zap', 'migrate'),
  jobOption('Run tests', 'lucide-flask-conical', 'run-tests'),
  jobOption('Complete setup wizard', 'lucide-list-checks', 'setup-wizard'),
  // The password cwcli generated for this site (`axi new-site --generate-admin-password`).
  ...(can('admin') ? [{ label: 'Show Administrator password', icon: 'lucide-key-round', onClick: showAdminPassword }] : []),
  menuOption('site.unlock', ctx.value),
  menuOption('bench.maintenance_off', { ...ctx.value, maintenance: health.value?.maintenance }, health.value),
  dangerGroup(['site.remove'], ctx.value),
])

// The address is built the way Frappe's get_url builds it (the site's host_name, else
// its name, with webserver_port appended while it is set; a localhost address on its
// published port), asked of the daemon fresh: never a guessed :8000.
const probe = ref({ loading: false, data: null, error: null })
async function checkUrl() {
  if (!running.value) return
  probe.value.loading = true
  try {
    const q = new URLSearchParams({ bench: String(index), site: siteName })
    probe.value.data = await getJsonUrl(project, q, host)
    probe.value.error = null
  } catch (e) {
    probe.value.error = e
  } finally {
    probe.value.loading = false
  }
}
// A site created with a generated Administrator password: cwcli kept it sealed on the
// machine and shows it to an Admin here, on request only.
const adminPassword = ref(null)
async function showAdminPassword() {
  try {
    const q = new URLSearchParams({ project, bench_path: bench.value?.path || '', site: siteName })
    adminPassword.value = await getJson(`${apiBase(host)}/sites/admin-password?${q}`)
  } catch (e) {
    adminPassword.value = { error: e?.message || String(e) }
  }
}
function keptDate(at) {
  return at ? new Date(at).toLocaleString() : 'at creation'
}
async function copyAdminPassword() {
  await navigator.clipboard.writeText(adminPassword.value.password)
}
// Developer mode: the cache's answer at once (detail.dev_modes), then a live read
// of the two config files; re-read when a dev-mode job for this site finishes.
const devLive = ref(null)
const devMode = computed(() => devLive.value || detail.data?.dev_modes?.[`${bench.value?.path}/${siteName}`] || null)
async function readDevMode() {
  if (!bench.value) return
  try { devLive.value = await getJson(`${apiBase(host)}/instances/${encodeURIComponent(project)}/dev-mode?bench_path=${encodeURIComponent(bench.value.path)}&site=${encodeURIComponent(siteName)}`) } catch { devLive.value = null }
}
watch(bench, (b) => b && readDevMode(), { immediate: true })
const seenDevJobs = new Set()
watch(jobList, (list) => {
  for (const j of list) {
    if (j.verb === 'dev-mode' && (j.host || null) === host && j.target?.project === project && j.target?.site === siteName && j.state === 'succeeded' && !seenDevJobs.has(j.key)) {
      seenDevJobs.add(j.key)
      readDevMode()
      loadDetail(project, { force: true, host })
    }
  }
})
// This site's maintenance mode, from the bench's report (core.maintenance reads every
// site): what Frappe answers it with, and the write that holds it there.
const siteMaintenance = computed(() => health.value?.maintenance?.sites?.find((s) => s.site === siteName) || null)
const maintenance = computed(() => {
  if (!health.value?.maintenance) return health.value?.web_site === siteName ? health.value.maintenance_mode : null
  if (siteMaintenance.value) return siteMaintenance.value.on
  return maintenanceSites(health.value.maintenance).includes(siteName)
})
const MAINTENANCE_CAUSE = {
  site: "set in the site's own site_config.json",
  bench: 'inherited from sites/common_site_config.json, bench-wide',
  cached: "Frappe is still answering from its config cache",
}
const maintenanceNote = computed(() => {
  const s = siteMaintenance.value
  if (maintenance.value == null) return 'read while the bench serves'
  if (!s && maintenance.value && health.value?.maintenance) return `${MAINTENANCE_CAUSE.site}; the web server answers it as the default site, but its scheduler stays stopped`
  if (!s?.on) return 'read live while the bench serves'
  if (s.cause === 'served_as') return `answered as the default site ${s.served_as}, which is in maintenance mode`
  return MAINTENANCE_CAUSE[s.cause] || 'answers HTTP 503'
})
// Its public address, from the store of the machine it is on: published with that
// machine's own integrations, which the fact says.
const pub = computed(() => (bench.value ? publicationAt(siteName, project, bench.value.path, publicationsFor(host) || {}) : null))
const heroFacts = computed(() => [
  ...(host ? [{ label: 'Machine', value: hostName(host) }] : []),
  ...(pub.value ? [{ label: 'Public address', value: `${pub.value.url || 'publishing'} · ${settingsOwner(host, hostName)} integrations` }] : []),
  { label: 'Instance', value: project },
  { label: 'Bench', value: bench.value ? `${benchName(bench.value)} (--bench ${bench.value.index})` : `#${index}` },
  { label: 'Installed apps', value: String(apps.value.length) },
  { label: 'Maintenance mode', value: maintenance.value == null ? 'unknown' : maintenance.value ? 'on' : 'off' },
])
</script>

<template>
  <PageHero icon="lucide-globe" :title="siteName" :facts="heroFacts" :crumbs="[
      { label: 'Instances', route: '/instances' },
      ...(host ? [{ label: hostName(host), route: '/instances' }] : []),
      { label: project, route: instancePath(where) },
      { label: bench ? benchName(bench) : `#${index}`, route: benchPath(where, index) },
      { label: siteName, route: route.path },
    ]">
    <template #badge><StatusBadge v-if="running && health?.web_site === siteName" :token="health.overall" size="lg" /><Badge v-if="site?.name === bench?.default_site" size="lg" theme="gray" variant="outline" label="default site" /><DevModeBadge :state="devMode" size="lg" /><RemoteHostBadge :host="host" size="md" /></template>
    <template #actions>
      <Tooltip v-if="devMode && can('operator')" :text="devMode.source === 'common' ? 'Set bench-wide in common_site_config.json; the dialog can change it there' : 'Changes developer_mode for this site, then clears its cache'">
        <Button variant="subtle" :icon-left="devMode.effective ? 'lucide-code-xml' : 'lucide-code'" :label="devMode.effective ? 'Turn developer mode off' : 'Turn developer mode on'" @click="openAction(devMode.effective ? 'site.dev_mode_off' : 'site.dev_mode_on', ctx)" />
      </Tooltip>
      <Tooltip :text="running ? (host ? `Probe the URL on ${hostName(host)} and open it; it must resolve from this browser` : 'Probe the host URL and open it') : 'Start the instance to open the site'">
        <Button variant="solid" icon-left="lucide-external-link" label="Open site" @click="openAction('site.open', ctx)" />
      </Tooltip>
      <Dropdown :options="more" align="end"><Button icon="lucide-ellipsis" aria-label="More actions" /></Dropdown>
    </template>
  </PageHero>

  <LoadingText v-if="detail.loading && !detail.data" class="px-3 pt-5 sm:px-5" text="Reading the cache..." />
  <div v-else-if="!site" class="px-3 pt-5 sm:px-5">
    <Alert theme="gray" :title="`${siteName} is not in the cache for bench #${index}`" :description="detail.error ? detail.error.message : 'A full inspect re-reads the sites from the container.'" />
    <div class="mt-4 max-w-sm"><CommandLine :command="`cwcli inspect ${project} --update`" /></div>
  </div>
  <div v-else class="space-y-8 px-3 pb-20 pt-5 sm:px-5">
    <HealthReasons v-if="running && !inst?.probe_error" :bench="health" :inst="inst" :ctx="ctx" :site="siteName" />
    <MaintenanceAlert v-if="running" :maintenance="health?.maintenance" :ctx="ctx" :site="siteName" />
    <div v-if="adminPassword" class="flex items-center gap-3 rounded-6 border border-outline-gray-1 p-4" role="region" aria-label="Administrator password">
      <div class="min-w-0 flex-1">
        <div class="text-sm text-ink-gray-5">Administrator password</div>
        <div v-if="adminPassword.error" class="mt-1.5 text-sm text-ink-red-6">{{ adminPassword.error }}</div>
        <template v-else-if="adminPassword.kept">
          <div class="mt-1.5 break-all font-mono text-sm text-ink-gray-8">{{ adminPassword.password }}</div>
          <div class="mt-1 text-sm text-ink-gray-5">The Administrator password cwcli generated when it created this site (kept {{ keptDate(adminPassword.kept_at) }}); a change made later inside the site is not reflected here.</div>
        </template>
        <div v-else-if="adminPassword.changed_at" class="mt-1.5 text-sm text-ink-gray-6">Changed outside CWUI on {{ keptDate(adminPassword.changed_at) }}, so cwcli no longer keeps this site's password.</div>
        <div v-else class="mt-1.5 text-sm text-ink-gray-6">cwcli did not generate this site's password, so it keeps none.</div>
      </div>
      <Button v-if="adminPassword.kept" size="sm" variant="subtle" icon-left="lucide-copy" label="Copy" @click="copyAdminPassword" />
      <Button size="sm" variant="ghost" icon="lucide-x" aria-label="Hide the password" @click="adminPassword = null" />
    </div>
    <section class="grid gap-4 md:grid-cols-3">
      <div class="rounded-6 border border-outline-gray-1 p-4">
        <div class="flex items-center justify-between text-sm text-ink-gray-5">
          <span>Address</span>
          <Button v-if="running" size="xs" variant="ghost" icon="lucide-refresh-cw" aria-label="Check the address" :loading="probe.loading" @click="checkUrl" />
        </div>
        <div class="mt-1.5 break-all font-mono text-sm text-ink-gray-8">
          <template v-if="!running">not serving</template>
          <template v-else-if="probe.data">{{ probe.data.url || 'not serving' }}</template>
          <template v-else-if="probe.error">unknown</template>
          <template v-else>not checked</template>
        </div>
        <div class="mt-1 text-xs text-ink-gray-5">
          <template v-if="!running">the instance is stopped</template>
          <template v-else-if="probe.data && probe.data.url">{{ probe.data.reachable ? `answers HTTP ${probe.data.http_code}` : 'resolved, but did not answer' }}{{ probe.data.source === 'host_name' ? ' · its host_name' : '' }}{{ probe.data.internal_port ? " · includes the bench's port" : '' }}{{ host ? ` · an address on ${hostName(host)}` : '' }}</template>
          <template v-else-if="probe.data">{{ probe.data.reason || 'no address resolves for this site' }}</template>
          <template v-else-if="probe.error">{{ probe.error.message }}</template>
          <template v-else>resolved on request, the way Frappe builds it</template>
        </div>
      </div>
      <div class="rounded-6 border border-outline-gray-1 p-4">
        <div class="text-sm text-ink-gray-5">Maintenance mode</div>
        <div class="mt-1.5 text-base text-ink-gray-8">{{ maintenance == null ? 'unknown' : maintenance ? 'on' : 'off' }}</div>
        <div class="mt-1 text-xs text-ink-gray-5">{{ maintenanceNote }}</div>
      </div>
      <div class="rounded-6 border border-outline-gray-1 p-4">
        <div class="text-sm text-ink-gray-5">Bench</div>
        <div class="mt-1.5 truncate text-base text-ink-gray-8">{{ benchName(bench) }} <span class="font-mono text-sm text-ink-gray-5">#{{ bench.index }}</span></div>
        <div class="mt-1 truncate font-mono text-xs text-ink-gray-5">{{ bench.path }}</div>
      </div>
    </section>

    <section>
      <div class="flex items-baseline gap-2">
        <h2 class="text-lg-semibold text-ink-gray-9">Installed apps</h2>
        <Badge size="sm" :theme="site.installed_apps_verified ? 'green' : 'gray'" variant="outline" :label="site.installed_apps_verified ? 'verified' : 'remembered'" />
      </div>
      <p class="mt-1 text-p-sm text-ink-gray-5">{{ site.installed_apps_verified ? 'Read live by a full inspect.' : 'From the cache. A full inspect re-reads them from the running container.' }}</p>
      <List class="-mx-3 list-row-px-3 mt-3" :columns="{ base: ['minmax(0,1fr)', '6rem', '2.5rem'], md: ['minmax(12rem,1.5fr)', '7rem', 'minmax(0,1fr)', '8rem', '2.5rem'] }" :row-height="44">
        <ListHeader>
          <ListHeaderCell>App</ListHeaderCell>
          <ListHeaderCell>Version</ListHeaderCell>
          <ListHeaderCell class="max-md:hidden">Branch at install</ListHeaderCell>
          <ListHeaderCell class="max-md:hidden">Source</ListHeaderCell>
          <ListHeaderCell />
        </ListHeader>
        <ListRows :items="apps" row-key="name" v-slot="{ item }">
          <ListRow :on-click="appOpener(host, item.name)">
            <!-- A remote host's row opens no panel: the app panel is this machine's catalog. -->
            <AppNameCell :app="catalogApp(item.name)" :name="item.name" />
            <ListCell><span class="tabular-nums text-sm text-ink-gray-6">{{ item.version || 'unknown' }}</span></ListCell>
            <ListCell class="max-md:hidden"><span class="truncate font-mono text-sm text-ink-gray-6">{{ item.branch || 'unknown' }}</span></ListCell>
                      <!-- Captain note 53: where the app comes from, with the source's icon. The catalog is this machine's, so a remote site's source is the plain name. -->
            <ListCell class="gap-1.5 overflow-hidden max-md:hidden"><template v-if="!host"><img v-if="hostIcon(catalogAppFor(item.name, project, index).source?.host)" :src="hostIcon(catalogAppFor(item.name, project, index).source?.host)" class="size-3.5 rounded-sm" alt="" /><span v-else :class="sourceIcon(catalogAppFor(item.name, project, index))" class="size-3.5 text-ink-gray-5" aria-hidden="true" /><span class="truncate text-sm text-ink-gray-6">{{ sourceLabel(catalogAppFor(item.name, project, index)) }}</span></template><span v-else class="truncate text-sm text-ink-gray-5">on {{ hostName(host) }}</span></ListCell>
            <ListCell class="justify-end" @click.stop.prevent>
              <Dropdown :options="appMenu(item.name)" align="end">
                <Button size="xs" variant="ghost" icon="lucide-ellipsis" :aria-label="`Actions for ${item.name}`" />
              </Dropdown>
            </ListCell>
          </ListRow>
        </ListRows>
      </List>
    </section>

    <section id="backups">
      <div class="flex items-baseline gap-2">
        <h2 class="text-lg-semibold text-ink-gray-9">Backups</h2>
        <span class="text-xs text-ink-gray-5">{{ host ? `this site's sets in ${hostName(host)}'s store; restore and transfer run from that machine's own UI` : "this site's sets in the store outside the instance; they survive a removal" }}</span>
      </div>
      <div class="mt-3"><SiteBackupsPane :project="project" :host="host" :bench="String(index)" :bench-path="bench.path" :site="siteName" :running="!!running" /></div>
    </section>

    <section>
      <div class="flex items-baseline gap-2">
        <h2 class="text-lg-semibold text-ink-gray-9">Logs</h2>
        <span class="text-xs text-ink-gray-5">this site's own: its Frappe log files, its Error Log</span>
      </div>
      <div class="mt-3"><SiteLogsPane :project="project" :host="host" :bench="String(index)" :bench-path="bench.path" :site="siteName" :running="!!running" /></div>
    </section>
  </div>
</template>
