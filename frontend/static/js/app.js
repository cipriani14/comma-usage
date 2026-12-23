// Global Application State
let currentRange = '7d';
let engagementChartInstance = null;
let milesChartInstance = null;
let allRoutesData = [];
let currentSummary = null;
let currentTrips = [];
let currentSettings = null;
let syncPolling = false;

// Detect user browser location timezone (e.g. "America/Denver", "America/New_York")
const userTimezone = Intl.DateTimeFormat().resolvedOptions().timeZone || 'UTC';

// Escape a value for safe insertion into HTML markup or attributes.
function escapeHtml(value) {
  return String(value ?? '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}

// Pull a human-readable error message out of a FastAPI error response.
async function errorMessage(res, fallback) {
  try {
    const body = await res.json();
    if (typeof body.detail === 'string') return body.detail;
    if (Array.isArray(body.detail) && body.detail.length > 0) {
      return body.detail.map(d => String(d.msg || '').replace(/^Value error, /, '')).join('; ');
    }
  } catch (_) { /* not JSON */ }
  return fallback;
}

function bindEventHandlers() {
  document.querySelectorAll('[data-action="open-settings"]').forEach(el =>
    el.addEventListener('click', () => toggleSettingsModal(true)));
  document.querySelectorAll('[data-action="close-settings"]').forEach(el =>
    el.addEventListener('click', () => toggleSettingsModal(false)));
  document.querySelectorAll('[data-action="sync"]').forEach(el =>
    el.addEventListener('click', () => triggerSync()));
  document.querySelectorAll('[data-range]').forEach(el =>
    el.addEventListener('click', () => setRangeFilter(el.dataset.range)));

  const search = document.getElementById('table-search');
  if (search) search.addEventListener('input', filterTable);

  const form = document.getElementById('settings-form');
  if (form) form.addEventListener('submit', saveSettings);
}

document.addEventListener('DOMContentLoaded', () => {
  bindEventHandlers();

  // Initialize Lucide icons if available
  if (window.lucide) {
    lucide.createIcons();
  }

  // Load settings & initial analytics data
  loadSettings();
  loadDashboardData();
  resumeRunningSync();
});

// If a sync is already running (e.g. the startup catch-up), follow it.
async function resumeRunningSync() {
  try {
    const res = await fetch('/api/sync/status');
    if (!res.ok) return;
    const st = await res.json();
    if (st.running && !syncPolling) {
      renderSyncBadge(currentSettings || {}, true);
      await pollSyncStatus();
    }
  } catch (_) { /* ignore */ }
}

// Load settings status from API
function formatDateTime(iso) {
  if (!iso) return null;
  const dt = new Date(iso.endsWith('Z') || iso.includes('+') ? iso : iso + 'Z');
  if (isNaN(dt)) return null;
  return dt.toLocaleString(undefined, { month: 'short', day: 'numeric', year: 'numeric', hour: '2-digit', minute: '2-digit' });
}

// Load settings & sync status from the API and update header, banner and modal.
async function loadSettings() {
  try {
    const tzDisplay = document.getElementById('user-tz-display');
    if (tzDisplay) tzDisplay.textContent = userTimezone;

    const res = await fetch('/api/settings');
    if (!res.ok) return;
    const settings = await res.json();
    currentSettings = settings;
    if (currentSummary) updateMetricCards(currentSummary);  // lifetime totals for All time

    renderSyncBadge(settings);
    renderAlertBanner(settings);

    const jwtStatus = document.getElementById('jwt-status');
    if (jwtStatus) {
      if (!settings.comma_jwt_set) {
        jwtStatus.textContent = 'No token saved yet.';
      } else if (settings.jwt_expires_at) {
        const when = new Date(settings.jwt_expires_at).toLocaleDateString(undefined, { month: 'short', day: 'numeric', year: 'numeric' });
        jwtStatus.textContent = settings.jwt_days_left < 0
          ? `Saved token expired on ${when}.`
          : `Saved token expires ${when} (${settings.jwt_days_left} days).`;
      } else {
        jwtStatus.textContent = 'A token is saved.';
      }
    }

    const history = document.getElementById('sync-history');
    if (history) {
      const parts = [];
      if (settings.oldest_route_at) {
        parts.push(`Stored drives: ${settings.total_routes_synced}, from ${formatDateTime(settings.oldest_route_at)} to ${formatDateTime(settings.newest_route_at)}.`);
      }
      if (settings.comma_lifetime_drives != null) {
        parts.push(`comma reports ${settings.comma_lifetime_drives} drives / ${Math.round(settings.comma_lifetime_miles || 0)} mi lifetime.`);
      }
      if (settings.missing_drives > 0 && settings.device_checked_at) {
        parts.push(`${settings.missing_drives} of comma's drives aren't stored here and can't be recovered: your device no longer had them when it was last checked (${formatDateTime(settings.device_checked_at)}). The device deletes its oldest drives when storage fills up.`);
      }
      history.textContent = parts.join(' ');
    }

    const schedule = document.getElementById('sync-schedule');
    if (schedule && settings.sync_hours && settings.sync_hours.length) {
      schedule.textContent = `Syncs automatically at ${settings.sync_hours.join(', ')} (${settings.user_timezone}).`;
    }

    if (settings.dongle_id) document.getElementById('input-dongle').value = settings.dongle_id;
    if (settings.sync_time) document.getElementById('input-sync-time').value = settings.sync_time;
  } catch (err) {
    console.error('Error loading settings:', err);
  }
}

function renderSyncBadge(settings, running = false) {
  const badge = document.getElementById('sync-status-badge');
  if (!badge) return;
  badge.classList.remove('error', 'running');
  let text;
  if (running) {
    badge.classList.add('running');
    text = 'Syncing…';
  } else if (settings.last_sync_status === 'error') {
    badge.classList.add('error');
    text = 'Last sync failed';
  } else if (settings.last_synced_at) {
    text = `Synced ${formatDateTime(settings.last_synced_at)} (${Number(settings.total_routes_synced) || 0} trips)`;
  } else {
    text = 'Not synced';
  }
  badge.innerHTML = '<span class="status-dot"></span>';
  badge.appendChild(document.createTextNode(text));
}

function hoursSince(iso) {
  if (!iso) return null;
  const dt = new Date(iso.endsWith('Z') || iso.includes('+') ? iso : iso + 'Z');
  return isNaN(dt) ? null : (Date.now() - dt.getTime()) / 3600000;
}

function renderAlertBanner(settings) {
  const banner = document.getElementById('alert-banner');
  const text = document.getElementById('alert-banner-text');
  if (!banner || !text) return;

  const sinceOk = hoursSince(settings.last_synced_at);
  let message = null;
  let level = 'warning';
  if (settings.comma_jwt_set && settings.jwt_days_left != null && settings.jwt_days_left < 0) {
    message = 'Your comma token has expired, so no new drives are being synced. Create a new one at jwt.comma.ai and save it in Settings. comma only lists the last ~3 days of drives, so do this soon.';
    level = 'error';
  } else if (settings.last_sync_status === 'error' && settings.last_sync_message) {
    const stale = sinceOk != null && sinceOk >= 36 ? ` No successful sync for ${Math.floor(sinceOk)} hours; comma only lists the last ~3 days of drives.` : '';
    message = `Last sync failed: ${settings.last_sync_message}${stale}`;
    level = 'error';
  } else if (settings.comma_jwt_set && settings.jwt_days_left != null && settings.jwt_days_left <= 14) {
    message = `Your comma token expires in ${settings.jwt_days_left} day${settings.jwt_days_left === 1 ? '' : 's'}. Create a new one at jwt.comma.ai before then to avoid gaps.`;
  } else if (settings.missing_drives > 0 && !settings.device_checked_at) {
    message = `comma counts ${settings.missing_drives} more drive${settings.missing_drives === 1 ? '' : 's'} than are stored here. To recover them from your device, switch the car on, wait a minute, then click Sync now.`;
  } else if (settings.estimated_routes > 0) {
    message = `${settings.estimated_routes} drives from the previous version still have estimated engagement; they are re-measured with real data over the next syncs.`;
  }

  banner.classList.toggle('hidden', !message);
  banner.classList.toggle('error', level === 'error');
  text.textContent = message || '';
}

// Fetch dashboard analytics & table routes
async function loadDashboardData() {
  try {
    const res = await fetch(`/api/analytics?range_type=${currentRange}`);
    if (!res.ok) throw new Error("Failed to load analytics");
    const data = await res.json();

    currentSummary = data.summary;
    currentTrips = data.trip_breakdown;

    updateMetricCards(data.summary);
    renderCategoryBreakdown(data.summary.categories);
    renderModels(data.summary.models);
    renderWeeklyHeatmap(data.summary.weekly_heatmap);
    renderAchievements(data.summary.achievements);
    renderCharts(data.trip_breakdown);
    fetchRoutesTable();

    if (window.lucide) {
      lucide.createIcons();
    }
  } catch (err) {
    console.error("Dashboard error:", err);
    showToast("Error loading analytics data", "error");
  }
}

// Update summary metrics cards
function fmtMiles(value) {
  return (value || 0).toLocaleString(undefined, { minimumFractionDigits: 1, maximumFractionDigits: 1 });
}

function setText(id, value) {
  const el = document.getElementById(id);
  if (el) el.textContent = value;
}

// Update summary metrics cards
function updateMetricCards(summary) {
  const hasData = summary.measured_drives > 0;
  const measuredMiles = summary.measured_miles || 0;
  const pct = (part) => hasData && measuredMiles > 0 ? `${(part / measuredMiles * 100).toFixed(1)}%` : '--%';

  // All time: comma's lifetime totals also count drives the device deleted
  // before they were stored here (no engagement data, but real miles).
  const life = currentRange === 'all' ? currentSettings : null;
  const lifeDrives = life && life.comma_lifetime_drives != null && life.comma_lifetime_drives > summary.total_drives;
  const lifeMiles = life && life.comma_lifetime_miles != null && life.comma_lifetime_miles > summary.total_miles;
  setText('metric-total-drives', (lifeDrives ? life.comma_lifetime_drives : summary.total_drives).toLocaleString());
  setText('metric-total-miles', fmtMiles(lifeMiles ? life.comma_lifetime_miles : summary.total_miles));
  setText('metric-total-drives-note', lifeDrives ? `per comma; ${summary.total_drives.toLocaleString()} stored here` : '');
  setText('metric-total-miles-note', lifeMiles ? `per comma; ${fmtMiles(summary.total_miles)} mi stored here` : '');
  setText('metric-engaged-miles', hasData ? fmtMiles(summary.engaged_miles) : '--');
  setText('metric-disengaged-miles', hasData ? fmtMiles(summary.disengaged_miles) : '--');
  setText('metric-engaged-miles-pct', pct(summary.engaged_miles));
  setText('metric-disengaged-miles-pct', pct(summary.disengaged_miles));
  setText('metric-overall-engagement', hasData ? `${summary.overall_engagement_percentage.toFixed(1)}%` : '--%');

  setText('metric-disengagements-rate', hasData ? summary.disengagements_per_100_miles.toFixed(1) : '--');
  setText('metric-clean-streak', hasData ? summary.longest_clean_drive_miles.toFixed(1) : '--');
  setText('metric-health-score', summary.autonomy_health_score ?? '--');

  const score = summary.autonomy_health_score;
  setText('metric-health-label', score == null ? 'No data' : score >= 85 ? 'Excellent' : score >= 70 ? 'Good' : score >= 50 ? 'Fair' : 'Low');

  const unmeasured = summary.total_drives - summary.measured_drives;
  setText('coverage-note', unmeasured > 0
    ? `Engagement figures cover ${summary.measured_drives} of ${summary.total_drives} drives (${unmeasured} without comma engagement data)`
    : 'Comma totals include full control & assisted steering');
}

// Render Feature 2: Trip Category Breakdown
function renderCategoryBreakdown(categories) {
  if (!categories) return;
  for (const key of ['city', 'commute', 'highway']) {
    const cat = categories[key] || { count: 0, total_miles: 0, engagement_percentage: 0, measured_count: 0 };
    const measured = cat.measured_count > 0;
    setText(`cat-${key}-pct`, measured ? `${cat.engagement_percentage.toFixed(1)}%` : '--%');
    const bar = document.getElementById(`cat-${key}-bar`);
    if (bar) bar.style.width = `${measured ? Math.min(100, cat.engagement_percentage) : 0}%`;
    setText(`cat-${key}-count`, `${cat.count} trips`);
    setText(`cat-${key}-miles`, `${cat.total_miles.toFixed(1)} mi total`);
  }
}

// Model names as shown; the full name is in the tooltip.
// "Fairy Tale Model v1.1 (November 20, 2026) via JetLink" -> "Fairy Tale v1.1 · JetLink"
function shortModelName(name) {
  const short = name
    .replace(/ \([A-Z][a-z]+ \d{1,2}, \d{4}\)/g, '')
    .replace(/ Model(?= v\d| via JetLink| \+|$)/g, '');
  return short.startsWith('Mixed: ')
    ? short.replace(' via JetLink', '').replace(/ \(Default\)$/, '')
    : short.replace(/ via JetLink$/, ' · JetLink');
}

// Which model was driving at each disengagement, for drives with JetLink on
function disengagementSplit(r) {
  const big = Number(r.jetlink_disengagements) || 0;
  const small = Number(r.small_disengagements) || 0;
  const waiting = Number(r.waiting_disengagements) || 0;
  if (r.jetlink_disengagements == null || !(big + small)) return '';
  const line = text => `<div style="font-size: 0.68rem; color: var(--text-muted); white-space: nowrap;">${text}</div>`;
  return line(`${big} JetLink · ${small} on-device`) +
    (waiting ? line(`${waiting} with JetLink waiting to take over`) : '');
}

// Render the driving model comparison
function renderModels(models) {
  const card = document.getElementById('models-card');
  const tbody = document.getElementById('models-table-body');
  if (!card || !tbody) return;
  const known = (models || []).some(m => m.name);
  card.classList.toggle('hidden', !known);
  if (!known) return;
  // Two builds of a model can differ only by date: show those in full.
  const shorts = models.map(m => m.name ? shortModelName(m.name) : 'Unknown');
  const label = (m, i) => shorts.filter(s => s === shorts[i]).length > 1 && m.name ? m.name : shorts[i];
  tbody.innerHTML = models.map((m, i) => `
    <tr>
      <td style="font-weight: 500; color: var(--text-primary);" title="${escapeHtml(m.name || '')}">${escapeHtml(label(m, i))}</td>
      <td class="text-right">${m.drives}</td>
      <td class="text-right">${fmtMiles(m.total_miles)}</td>
      <td class="text-right">${m.engagement_percentage == null ? '—' : `${m.engagement_percentage.toFixed(1)}%`}</td>
      <td class="text-right">${m.disengagements == null ? '—' : Number(m.disengagements)}</td>
      <td class="text-right">${m.disengagements_per_100_miles == null ? '—' : m.disengagements_per_100_miles.toFixed(1)}</td>
    </tr>
  `).join('');
}

// Render Feature 4: Weekly Driving Heatmap (7 Days x 4 Time Slots)
function renderWeeklyHeatmap(heatmap) {
  const grid = document.getElementById('heatmap-grid');
  if (!grid || !heatmap || heatmap.length === 0) return;

  const days = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"];
  let html = '';

  for (let d_idx = 0; d_idx < 7; d_idx++) {
    const dayCells = heatmap.filter(c => c.day_index === d_idx);
    
    html += `<div class="heatmap-day-column">`;
    html += `<span class="heatmap-day-label">${days[d_idx]}</span>`;
    
    dayCells.forEach(cell => {
      let bg = 'rgba(30, 41, 59, 0.5)';
      if (cell.intensity > 0) {
        const alpha = Math.max(0.2, cell.intensity);
        bg = `rgba(16, 185, 129, ${alpha})`;
      }

      const tooltipText = escapeHtml(`${cell.day_name} ${cell.slot_name}: ${cell.trip_count} trips, ${cell.miles} mi`);
      html += `
        <div class="heatmap-cell" style="background: ${bg};" title="${tooltipText}"></div>
      `;
    });

    html += `</div>`;
  }

  grid.innerHTML = html;
}

// Render Feature 5: Achievements & Milestone Badges
function renderAchievements(achievements) {
  const container = document.getElementById('achievements-grid');
  if (!container || !achievements) return;

  container.innerHTML = achievements.map(b => {
    const iconName = escapeHtml(b.icon || 'award');
    const isUnlocked = b.unlocked;
    const cardClass = isUnlocked ? 'badge-card unlocked' : 'badge-card';
    const statusText = escapeHtml(isUnlocked ? 'Unlocked 🏆' : (b.progress_text || 'Locked'));
    const statusColor = isUnlocked ? 'color: #10B981;' : 'color: var(--text-muted);';

    return `
      <div class="${cardClass}">
        <div class="badge-icon-box">
          <i data-lucide="${iconName}" style="width: 22px; height: 22px;"></i>
        </div>
        <div class="badge-info">
          <h4>${escapeHtml(b.title)}</h4>
          <p>${escapeHtml(b.description)}</p>
          <span class="badge-status" style="${statusColor}">${statusText}</span>
        </div>
      </div>
    `;
  }).join('');
}

// Render Chart.js visual graphs
function renderCharts(trips) {
  document.getElementById('chart-trips-count').innerText = `${trips.length} trips`;

  const labels = trips.map(t => t.date_str);
  
  // Drives without engagement data show as gaps / grey bars, not as 0%.
  const engagementData = trips.map(t =>
    t.measured ? Math.min(100.0, Math.max(0.0, t.engagement_percentage)) : null);

  const commaMilesData = trips.map(t => t.measured ? t.engaged_miles : 0.0);
  const manualMilesData = trips.map(t => t.measured ? Math.max(0.0, t.disengaged_miles) : 0.0);
  const unknownMilesData = trips.map(t => t.measured ? 0.0 : t.distance);

  // --- Chart 1: Engagement % per trip ---
  const canvas1 = document.getElementById('engagementChart');
  if (canvas1) {
    const ctx1 = canvas1.getContext('2d');
    if (engagementChartInstance) engagementChartInstance.destroy();

    const gradient1 = ctx1.createLinearGradient(0, 0, 0, 240);
    gradient1.addColorStop(0, 'rgba(16, 185, 129, 0.4)');
    gradient1.addColorStop(1, 'rgba(16, 185, 129, 0.0)');

    engagementChartInstance = new Chart(ctx1, {
      type: 'line',
      data: {
        labels: labels,
        datasets: [{
          label: 'Engagement %',
          data: engagementData,
          borderColor: '#10B981',
          borderWidth: 2.5,
          backgroundColor: gradient1,
          fill: true,
          tension: 0.35,
          pointBackgroundColor: '#10B981',
          pointRadius: trips.length > 30 ? 2 : 4,
          pointHoverRadius: 6,
          spanGaps: true
        }]
      },
      options: {
        responsive: true,
        maintainAspectRatio: false,
        plugins: {
          legend: { display: false },
          tooltip: {
            backgroundColor: '#1E293B',
            titleColor: '#F8FAFC',
            bodyColor: '#10B981',
            borderColor: 'rgba(255,255,255,0.1)',
            borderWidth: 1,
            callbacks: {
              label: (ctx) => ` Comma Control: ${ctx.parsed.y.toFixed(1)}%`
            }
          }
        },
        scales: {
          x: {
            grid: { display: false },
            ticks: { color: '#64748B', font: { size: 10 }, maxTicksLimit: 8 }
          },
          y: {
            min: 0,
            max: 100,
            grid: { color: 'rgba(255,255,255,0.05)' },
            ticks: {
              color: '#64748B',
              font: { size: 10 },
              callback: (val) => `${val}%`
            }
          }
        }
      }
    });
  }

  // --- Chart 2: Miles breakdown (Comma vs Manual) ---
  const canvas2 = document.getElementById('milesChart');
  if (canvas2) {
    const ctx2 = canvas2.getContext('2d');
    if (milesChartInstance) milesChartInstance.destroy();

    milesChartInstance = new Chart(ctx2, {
      type: 'bar',
      data: {
        labels: labels,
        datasets: [
          {
            label: 'Comma Miles',
            data: commaMilesData,
            backgroundColor: '#10B981',
            borderRadius: 4
          },
          {
            label: 'Manual Miles',
            data: manualMilesData,
            backgroundColor: '#6366F1',
            borderRadius: 4
          },
          {
            label: 'No engagement data',
            data: unknownMilesData,
            backgroundColor: 'rgba(100, 116, 139, 0.45)',
            borderRadius: 4
          }
        ]
      },
      options: {
        responsive: true,
        maintainAspectRatio: false,
        plugins: {
          legend: { display: false },
          tooltip: {
            backgroundColor: '#1E293B',
            borderColor: 'rgba(255,255,255,0.1)',
            borderWidth: 1,
            callbacks: {
              label: (ctx) => ctx.parsed.y > 0 ? ` ${ctx.dataset.label}: ${ctx.parsed.y.toFixed(1)} mi` : null
            }
          }
        },
        scales: {
          x: {
            stacked: true,
            grid: { display: false },
            ticks: { color: '#64748B', font: { size: 10 }, maxTicksLimit: 8 }
          },
          y: {
            stacked: true,
            grid: { color: 'rgba(255,255,255,0.05)' },
            ticks: { color: '#64748B', font: { size: 10 } }
          }
        }
      }
    });
  }
}

// Fetch drive logs table
async function fetchRoutesTable() {
  try {
    const res = await fetch(`/api/routes?range_type=${currentRange}&limit=200`);
    if (!res.ok) return;
    allRoutesData = await res.json();
    renderTableRows(allRoutesData);
  } catch (err) {
    console.error("Table fetch error:", err);
  }
}

function renderTableRows(routes) {
  const tbody = document.getElementById('routes-table-body');
  if (!tbody) return;

  if (!routes || routes.length === 0) {
    tbody.innerHTML = `
      <tr>
        <td colspan="8" style="text-align: center; padding: 2.5rem; color: var(--text-muted);">
          No drive routes found for this range. Click "Settings" to enter your Comma JWT token and click "Sync now" to import your trips.
        </td>
      </tr>
    `;
    return;
  }

  tbody.innerHTML = routes.map(r => {
    const rawTime = r.start_time.endsWith('Z') ? r.start_time : (r.start_time + 'Z');
    const dt = new Date(rawTime);
    const dateStr = escapeHtml(dt.toLocaleDateString(undefined, { month: 'short', day: 'numeric', year: 'numeric' }));
    const timeStr = escapeHtml(dt.toLocaleTimeString(undefined, { hour: '2-digit', minute: '2-digit' }));
    const durationMin = Math.round((r.duration || 0) / 60);
    const routeName = escapeHtml(r.route_name);
    const measured = r.engagement_source === 'events' && r.engaged_miles != null;

    let commaCell, disCell, engCell;
    if (measured) {
      const engPct = r.engagement_percentage ?? 0;
      const style = engPct < 50
        ? 'background: rgba(245, 158, 11, 0.12); color: #F59E0B; border: 1px solid rgba(245, 158, 11, 0.2);'
        : 'background: rgba(16, 185, 129, 0.12); color: #10B981; border: 1px solid rgba(16, 185, 129, 0.2);';
      commaCell = `<td class="text-right" style="color: #10B981; font-weight: 600;">${r.engaged_miles.toFixed(1)} mi</td>`;
      disCell = `<td class="text-right">${Number(r.disengagement_count) || 0}${disengagementSplit(r)}</td>`;
      engCell = `<td class="text-right"><span style="display: inline-block; padding: 0.2rem 0.5rem; border-radius: 6px; font-size: 0.72rem; font-weight: 600; ${style}">${engPct.toFixed(1)}%</span></td>`;
    } else {
      const why = r.engagement_source === 'estimated'
        ? 'Imported by an older version; will be re-measured with real data on an upcoming sync'
        : r.engagement_source === 'partial'
          ? 'comma is still processing this drive; it will be measured on a later sync'
          : 'comma has no engagement data for this drive';
      commaCell = `<td class="text-right engagement-unknown">—</td>`;
      disCell = `<td class="text-right engagement-unknown">—</td>`;
      engCell = `<td class="text-right engagement-unknown" title="${escapeHtml(why)}">${r.engagement_source === 'partial' ? 'pending' : 'n/a'}</td>`;
    }

    return `
      <tr>
        <td style="font-weight: 500; color: var(--text-primary); white-space: nowrap;">
          <div>${dateStr}</div>
          <div style="font-size: 0.68rem; color: var(--text-muted); font-weight: 400;">${timeStr}</div>
        </td>
        <td class="table-route-name" title="${routeName}">${escapeHtml(r.route_name.split('|').pop())}</td>
        ${r.model_name
          ? `<td title="${escapeHtml([r.model_name, r.software].filter(Boolean).join('\n'))}">${escapeHtml(shortModelName(r.model_name))}${r.jetlink_share == null ? '' :
              `<div style="font-size: 0.68rem; color: var(--text-muted);">JetLink drove ${Math.round(r.jetlink_share * 100)}%</div>`}</td>`
          : '<td class="engagement-unknown" title="Not read from this drive\'s log yet, or comma has no log for it">—</td>'}
        <td class="text-right" style="font-weight: 600; color: var(--text-primary);">${(r.distance || 0).toFixed(1)} mi</td>
        <td class="text-right">${durationMin} min</td>
        ${commaCell}
        ${disCell}
        ${engCell}
      </tr>
    `;
  }).join('');
}

// Search filter on table
function filterTable() {
  const query = document.getElementById('table-search').value.toLowerCase();
  const filtered = allRoutesData.filter(r => `${r.route_name} ${r.model_name || ''} ${r.model_name ? shortModelName(r.model_name) : ''}`.toLowerCase().includes(query));
  renderTableRows(filtered);
}

// Date Range Filter Selector
function setRangeFilter(range) {
  currentRange = range;
  document.querySelectorAll('.range-pill').forEach(btn => {
    btn.classList.remove('active');
  });
  
  const activeBtn = document.getElementById(`pill-${range}`);
  if (activeBtn) {
    activeBtn.classList.add('active');
  }

  loadDashboardData();
}

// Trigger Manual Sync
// Start a sync and follow its progress.
async function triggerSync() {
  if (syncPolling) return;
  const icon = document.getElementById('sync-icon');
  try {
    const res = await fetch('/api/sync', { method: 'POST' });
    if (!res.ok) {
      showToast(await errorMessage(res, 'Sync failed to start'), 'warning');
      return;
    }
    if (icon) icon.style.animation = 'spin 1s linear infinite';
    renderSyncBadge(currentSettings || {}, true);
    await pollSyncStatus();
  } catch (err) {
    showToast('Failed to trigger sync', 'error');
  } finally {
    if (icon) icon.style.animation = 'none';
  }
}

async function pollSyncStatus() {
  syncPolling = true;
  try {
    for (;;) {
      await new Promise(r => setTimeout(r, 1500));
      const res = await fetch('/api/sync/status');
      if (!res.ok) break;
      const st = await res.json();
      if (st.running) {
        const badge = document.getElementById('sync-status-badge');
        if (badge && st.routes_total > 0) {
          badge.lastChild.textContent = `Syncing ${st.routes_done}/${st.routes_total}…`;
        }
        continue;
      }
      if (st.last_sync_message) {
        showToast(st.last_sync_message, st.last_sync_status === 'ok' ? 'success' : 'warning');
      }
      break;
    }
  } finally {
    syncPolling = false;
    loadSettings();
    loadDashboardData();
  }
}


// Modal Toggle & Settings Form Handler
function toggleSettingsModal(show) {
  const modal = document.getElementById('settings-modal');
  if (!modal) return;
  if (show) {
    modal.classList.remove('hidden');
  } else {
    modal.classList.add('hidden');
  }
}

async function saveSettings(e) {
  e.preventDefault();
  const jwt = document.getElementById('input-jwt').value;
  const dongle = document.getElementById('input-dongle').value;
  const syncTime = document.getElementById('input-sync-time').value;

  try {
    const res = await fetch('/api/settings', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ 
        comma_jwt: jwt, 
        dongle_id: dongle, 
        sync_time: syncTime,
        user_timezone: userTimezone
      })
    });
    
    if (!res.ok) {
      showToast(await errorMessage(res, 'Error saving settings'), 'error');
      return;
    }

    // Don't leave the token sitting in the form field.
    document.getElementById('input-jwt').value = '';
    showToast("Settings saved successfully", "success");
    toggleSettingsModal(false);
    
    // Refresh status right away (e.g. clear an "expired token" banner),
    // then sync automatically when a new token was entered.
    await loadSettings();
    if (jwt && jwt.trim().length > 0) {
      triggerSync();
    }
  } catch (err) {
    showToast("Error saving settings", "error");
  }
}

// Toast Alert System
function showToast(message, type = 'info') {
  const container = document.getElementById('toast-container');
  if (!container) return;

  const toast = document.createElement('div');
  toast.className = `toast ${type}`;
  const span = document.createElement('span');
  span.textContent = message;
  toast.appendChild(span);
  
  container.appendChild(toast);

  setTimeout(() => {
    toast.remove();
  }, 4000);
}
