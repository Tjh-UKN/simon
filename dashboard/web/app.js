const state = {
  rootDir: "",
  steps: [],
  stats: [],
  modules: [],
  slugs: [],
  ranks: {},
  selectedStat: null,
  selectedStep: null,
  selectedSlug: null,
  trendStart: null,
  trendEnd: null,
  trendChart: null,
  stepTrendChart: null,
  stepTrendFocusedIndex: null,
  trendFocusedIndex: null,
  hasData: false,
  trendViewport: null,
  // Hierarchy state
  hierarchyEnabled: false,
  hierarchyCurrentPath: null,
  hierarchyBreadcrumb: [],
  hierarchyNodes: [],
  hierarchySelectedRanks: [],
  hierarchyScope: "descendants",
  nodeSearchQuery: "",
  nodeSearchLoading: false,
  moduleBlacklistQuery: "",
  legendFilterQuery: "",
  legendFilterSnapshot: null,
  trendModules: [],
  trendSeries: [],
  trendTailPending: false,
  trendProgressActive: false,
  trendProgressPercent: 0,
  trendProgressMessage: "",
  rootCache: [],
  selectedRootKey: null,
  rootSessions: [],
  activeSessionId: null,
  compareSessionIds: [],
  serverRootDir: null,
  fullDataMode: false,
  trendMeta: null,
  trendNeedsRefresh: false,
  heatmapMeta: null,
  heatmapRows: [],
  heatmapRowsRaw: [],
  heatmapTailPending: false,
  heatmapNeedsRefresh: false,
  heatmapRanks: [],
  heatmapScale: null,
  moduleOrder: [],
  heatmapVirtual: {
    enabled: false,
    rowHeight: 44,
    visibleStart: 0,
    visibleEnd: 0,
    scrollHandler: null,
  },
};

let trendRequestCounter = 0;
let heatmapRequestCounter = 0;
let nodeSearchRefreshTimer = null;
let moduleBlacklistRefreshTimer = null;
let legendFilterRefreshTimer = null;
let trendViewportReloadTimer = null;
let trendProgressHideTimer = null;

const trendSelectionPlugin = {
  id: "trend-selection",
  beforeDatasetsDraw(chart) {
    const brush = chart.$brush;
    if (!brush || !brush.dragging) {
      return;
    }
    const chartArea = chart.chartArea;
    const ctx = chart.ctx;
    const startX = Math.min(brush.startX, brush.currentX);
    const endX = Math.max(brush.startX, brush.currentX);
    const width = Math.max(0, endX - startX);
    if (width < 2) {
      return;
    }
    ctx.save();
    ctx.fillStyle = "rgba(56, 189, 248, 0.12)";
    ctx.strokeStyle = "rgba(56, 189, 248, 0.6)";
    ctx.lineWidth = 1;
    ctx.setLineDash([6, 4]);
    ctx.fillRect(startX, chartArea.top, width, chartArea.bottom - chartArea.top);
    ctx.strokeRect(startX, chartArea.top, width, chartArea.bottom - chartArea.top);
    ctx.restore();
  },
};

const trendNonFinitePlugin = {
  id: "trend-non-finite",
  beforeDatasetsDraw(chart) {
    const runs = chart.options?.plugins?.trendNonFinite?.runs || chart.$nonFiniteRuns;
    if (!runs || !runs.length) {
      return;
    }
    const xScale = chart.scales?.x;
    const chartArea = chart.chartArea;
    if (!xScale || !chartArea) {
      return;
    }
    const ctx = chart.ctx;
    ctx.save();
    ctx.fillStyle = TREND_NONFINITE_BAND_FILL;
    ctx.strokeStyle = "rgba(248, 113, 113, 0.25)";
    runs.forEach((run) => {
      const startX = xScale.getPixelForValue(run.start);
      const endX = xScale.getPixelForValue(run.end);
      const left = Math.min(startX, endX);
      const right = Math.max(startX, endX);
      const width = Math.max(0, right - left);
      if (width < 2) {
        return;
      }
      ctx.fillRect(left, chartArea.top, width, chartArea.bottom - chartArea.top);
    });
    ctx.restore();
  },
};

let trendSelectionPluginRegistered = false;

async function jget(url, init) {
  const res = await fetch(url, init);
  if (!res.ok) {
    const msg = await res.text();
    throw new Error(msg || `${res.status} ${res.statusText}`);
  }
  return res.json();
}

async function jpost(url, payload, init) {
  const res = await fetch(
    url,
    {
      ...(init || {}),
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        ...(init && init.headers ? init.headers : {}),
      },
      body: JSON.stringify(payload),
    }
  );
  if (!res.ok) {
    const msg = await res.text();
    throw new Error(msg || `${res.status} ${res.statusText}`);
  }
  return res.json();
}

function $(id) {
  return document.getElementById(id);
}

function setText(id, value) {
  const node = $(id);
  if (node) {
    node.textContent = value;
  }
}

function delay(ms) {
  return new Promise((resolve) => {
    setTimeout(resolve, ms);
  });
}

function setLoadingBanner(id, visible, message, mode) {
  const node = $(id);
  if (!node) return;
  if (!visible) {
    node.hidden = true;
    delete node.dataset.mode;
    return;
  }
  const textNode = node.querySelector(".loading-text");
  if (textNode && typeof message === "string") {
    textNode.textContent = message;
  }
  if (mode) {
    node.dataset.mode = mode;
  } else {
    delete node.dataset.mode;
  }
  node.hidden = false;
}

function setHeatmapLoading(visible, message, mode) {
  setLoadingBanner("heatmap-loading", visible, message, mode);
}

function measureTrendPixelWidth() {
  const canvas = $("trend-chart");
  if (canvas) {
    const canvasWidth = canvas.clientWidth || canvas.offsetWidth || canvas.width;
    if (canvasWidth && canvasWidth > 0) {
      return Math.round(canvasWidth);
    }
    if (canvas.parentElement) {
      const parentWidth = canvas.parentElement.clientWidth || canvas.parentElement.offsetWidth;
      if (parentWidth && parentWidth > 0) {
        return Math.round(parentWidth);
      }
    }
  }
  const stage = document.querySelector(".trend-stage");
  if (stage && stage.clientWidth) {
    return Math.round(stage.clientWidth);
  }
  if (typeof window !== "undefined" && window.innerWidth) {
    return Math.round(window.innerWidth * 0.6);
  }
  return 0;
}

function getTrendViewportRangeForRequest() {
  const steps = state.steps || [];
  const stepsMin = steps.length ? steps[0] : null;
  const stepsMax = steps.length ? steps[steps.length - 1] : null;
  let min = null;
  let max = null;
  if (
    state.trendViewport &&
    Number.isFinite(state.trendViewport.min) &&
    Number.isFinite(state.trendViewport.max) &&
    state.trendViewport.min < state.trendViewport.max
  ) {
    min = Math.floor(state.trendViewport.min);
    max = Math.ceil(state.trendViewport.max);
  } else {
    min = state.trendStart != null ? state.trendStart : stepsMin;
    max = state.trendEnd != null ? state.trendEnd : stepsMax;
  }
  if (min != null && max != null && min > max) {
    const swap = min;
    min = max;
    max = swap;
  }
  if (stepsMin != null && min != null) {
    min = Math.max(min, stepsMin);
  }
  if (stepsMax != null && max != null) {
    max = Math.min(max, stepsMax);
  }
  if (min != null && max != null && min === max) {
    max = min + 1;
  }
  return { min, max };
}

function requestTrendViewportReload() {
  if (trendViewportReloadTimer) {
    clearTimeout(trendViewportReloadTimer);
    trendViewportReloadTimer = null;
  }
}

const APPLY_PROGRESS_STEPS = [
  { key: "apply", label: "Applying root directory", weight: 3 },
  { key: "overview", label: "Loading overview data", weight: 2 },
  { key: "heatmap", label: "Building heatmap view", weight: 2 },
  { key: "cache", label: "Updating recent roots", weight: 1 },
];

const HEATMAP_VIRTUAL_THRESHOLD = 600;
const HEATMAP_VIRTUAL_BUFFER = 8;
const HEATMAP_ROW_HEIGHT = 44;
const TREND_DEFAULT_MAX_SPAN = 500;
const NODE_SEARCH_DEBOUNCE_MS = 250;
const TREND_TOPK_LIMIT = 24;
const TREND_SCOPE_TOPK_LIMIT = 96;
const TREND_TAIL_CHUNK = 80;
const HEATMAP_TOPK_LIMIT = 60;
const HEATMAP_TAIL_CHUNK = 180;
const LAZY_FETCH_DELAY_MS = 160;
const TREND_FOCUS_DIM_COLOR = "rgba(148, 163, 184, 0.75)";
const TREND_FOCUS_DIM_WIDTH = 1.5;
const TREND_FOCUS_DIM_DASH = [6, 4];
const TREND_FOCUS_ACTIVE_WIDTH = 3;
const TREND_VIEWPORT_RELOAD_DELAY_MS = 150;
const TREND_NONFINITE_RUN_MIN = 3;
const TREND_NONFINITE_BAND_FILL = "rgba(248, 113, 113, 0.12)";
const TREND_NONFINITE_MARKER = "rgba(248, 113, 113, 0.9)";
const STEP_TREND_LINE_COLOR = "rgba(56, 189, 248, 0.9)";

let activeProgressTracker = null;

function startApplyProgress() {
  if (activeProgressTracker) {
    activeProgressTracker.finish();
    activeProgressTracker = null;
  }
  const tracker = createProgressTracker({
    title: "Applying root directory",
    steps: APPLY_PROGRESS_STEPS,
  });
  if (!tracker) {
    return null;
  }
  const cleanup = () => {
    if (activeProgressTracker === tracker) {
      activeProgressTracker = null;
    }
  };
  const originalFinish = tracker.finish.bind(tracker);
  tracker.finish = () => {
    originalFinish();
    cleanup();
  };
  const originalCancel = tracker.cancel.bind(tracker);
  tracker.cancel = () => {
    originalCancel();
    cleanup();
  };
  activeProgressTracker = tracker;
  return tracker;
}

function createProgressTracker(config) {
  const overlay = $("progress-overlay");
  const titleNode = $("progress-title");
  const percentNode = $("progress-percent");
  const messageNode = $("progress-message");
  const barNode = $("progress-bar-fill");
  const cancelBtn = $("progress-cancel");
  if (!overlay) {
    return null;
  }

  const controller = new AbortController();
  const steps = (config.steps || []).map((step) => ({
    key: String(step.key),
    label: step.label || String(step.key),
    weight: Number.isFinite(step.weight) ? Math.max(0.1, Number(step.weight)) : 1,
    progress: 0,
  }));
  const totalWeight = steps.reduce((sum, step) => sum + step.weight, 0) || 1;
  let dismissed = false;

  const defaultMessage = config.initialMessage || "Preparing...";
  if (titleNode && config.title) {
    titleNode.textContent = config.title;
  }
  if (messageNode) {
    messageNode.textContent = defaultMessage;
  }
  overlay.hidden = false;
  overlay.setAttribute("aria-hidden", "false");
  document.body.classList.add("progress-blocked");

  const render = () => {
    const done = steps.reduce((sum, step) => sum + step.progress * step.weight, 0);
    const percent = Math.round((done / totalWeight) * 100);
    if (percentNode) {
      percentNode.textContent = `${percent}%`;
    }
    if (barNode) {
      barNode.style.width = `${percent}%`;
    }
  };

  const setMessage = (key) => {
    const step = steps.find((item) => item.key === key);
    if (!step || !messageNode) {
      return;
    }
    messageNode.textContent = step.label;
  };

  const hide = () => {
    if (dismissed) {
      return;
    }
    dismissed = true;
    overlay.hidden = true;
    overlay.setAttribute("aria-hidden", "true");
    document.body.classList.remove("progress-blocked");
    if (cancelBtn) {
      cancelBtn.removeEventListener("click", cancelHandler);
    }
  };

  const tracker = {
    signal: controller.signal,
    cancelled: false,
    activate(key) {
      setMessage(key);
    },
    complete(key) {
      const step = steps.find((item) => item.key === key);
      if (!step) {
        return;
      }
      step.progress = 1;
      render();
    },
    async track(key, task) {
      const step = steps.find((item) => item.key === key);
      if (!step) {
        return task();
      }
      this.activate(key);
      try {
        const result = await task();
        this.complete(key);
        return result;
      } catch (error) {
        throw error;
      }
    },
    finish() {
      if (dismissed) {
        return;
      }
      steps.forEach((step) => {
        if (step.progress < 1) {
          step.progress = 1;
        }
      });
      render();
      hide();
    },
    cancel() {
      if (dismissed) {
        return;
      }
      this.cancelled = true;
      if (messageNode) {
        messageNode.textContent = "Cancelling...";
      }
      controller.abort();
      hide();
    },
    isAbortError(error) {
      return !!error && (error.name === "AbortError" || error.message === "AbortError");
    },
  };

  const cancelHandler = () => tracker.cancel();
  if (cancelBtn) {
    cancelBtn.disabled = false;
    cancelBtn.addEventListener("click", cancelHandler);
  }
  render();

  return tracker;
}

function normalizePath(value) {
  if (!value) return "";
  return value.replace(/\\/g, "/").toLowerCase();
}

function formatTimestamp(seconds) {
  if (!Number.isFinite(seconds) || seconds <= 0) {
    return "--";
  }
  try {
    return new Date(seconds * 1000).toLocaleString();
  } catch (_error) {
    return "--";
  }
}

function mixColor(ratio) {
  const start = [15, 23, 42];
  const end = [56, 189, 248];
  const clamp = Math.min(1, Math.max(0, ratio));
  const rgb = start.map((s, i) => Math.round(s + (end[i] - s) * clamp));
  return `rgba(${rgb[0]}, ${rgb[1]}, ${rgb[2]}, ${0.85})`;
}

function contrastColor(ratio) {
  return ratio > 0.55 ? "#04121f" : "#e2e8f0";
}

function formatNumber(value) {
  if (!Number.isFinite(value)) return "--";
  const abs = Math.abs(value);
  if (abs >= 1000) return value.toFixed(0);
  if (abs >= 100) return value.toFixed(1);
  if (abs >= 10) return value.toFixed(2);
  return value.toFixed(4).replace(/0+$/, "").replace(/\.$/, "");
}

function palette(index) {
  const hue = (index * 47) % 360;
  return `hsl(${hue}, 74%, 58%)`;
}

function populateSelect(select, items, selectedValue) {
  select.innerHTML = "";
  items.forEach((item) => {
    const option = document.createElement("option");
    option.value = item;
    option.textContent = item;
    if (item === selectedValue) {
      option.selected = true;
    }
    select.appendChild(option);
  });
  if (!items.length) {
    const option = document.createElement("option");
    option.value = "";
    option.textContent = "--";
    select.appendChild(option);
    select.disabled = true;
  } else {
    select.disabled = false;
  }
}

function updateMetadata(overview) {
  setText("meta-root", overview.root_dir || "Not set");
  setText("meta-steps", overview.steps.length.toString());
  setText("meta-modules", overview.modules.length.toString());
}

function updateStatSelect() {
  const select = $("stat-select");
  if (!select) return;
  if (!state.stats.length) {
    state.selectedStat = null;
    populateSelect(select, [], "");
    updateTrendCaption();
    return;
  }
  if (!state.selectedStat || !state.stats.includes(state.selectedStat)) {
    state.selectedStat = state.stats[0];
  }
  populateSelect(select, state.stats, state.selectedStat);
  updateTrendCaption();
}

function updateSlugSelect() {
  const select = $("slug-select");
  if (!select) return;
  const slugs = state.slugs || [];
  if (state.selectedSlug && !slugs.includes(state.selectedSlug)) {
    state.selectedSlug = null;
  }
  select.innerHTML = "";
  const autoOption = document.createElement("option");
  autoOption.value = "";
  autoOption.textContent = "Auto (default)";
  if (!state.selectedSlug) {
    autoOption.selected = true;
  }
  select.appendChild(autoOption);
  slugs.forEach((slug) => {
    const option = document.createElement("option");
    option.value = slug;
    option.textContent = slug;
    if (slug === state.selectedSlug) {
      option.selected = true;
    }
    select.appendChild(option);
  });
  select.disabled = !slugs.length;
  if (select.disabled) {
    select.value = "";
    state.selectedSlug = null;
  }
}

function computeDefaultTrendRange(steps) {
  if (!steps.length) {
    return [null, null];
  }
  const limit = Math.max(1, TREND_DEFAULT_MAX_SPAN);
  if (steps.length <= limit) {
    return [steps[0], steps[steps.length - 1]];
  }
  const startIndex = Math.max(0, steps.length - limit);
  return [steps[startIndex], steps[steps.length - 1]];
}

function normalizeStepValue(value, steps) {
  if (value == null || !Number.isFinite(value)) {
    return null;
  }
  if (!Array.isArray(steps) || !steps.length) {
    return value;
  }
  if (steps.includes(value)) {
    return value;
  }
  let closest = steps[0];
  let best = Math.abs(value - closest);
  steps.forEach((step) => {
    const diff = Math.abs(value - step);
    if (diff < best) {
      closest = step;
      best = diff;
    }
  });
  return closest;
}

function updateTrendRangeInputs() {
  const startInput = $("trend-start-input");
  const endInput = $("trend-end-input");
  if (!startInput || !endInput) return;

  const steps = state.steps || [];
  const disabled = !steps.length;
  startInput.disabled = disabled;
  endInput.disabled = disabled;

  if (disabled) {
    state.trendStart = null;
    state.trendEnd = null;
    startInput.value = "";
    endInput.value = "";
    return;
  }

  const [defaultStart, defaultEnd] = computeDefaultTrendRange(steps);
  if (state.trendStart == null || !steps.includes(state.trendStart)) {
    state.trendStart = defaultStart;
  }
  if (state.trendEnd == null || !steps.includes(state.trendEnd)) {
    state.trendEnd = defaultEnd;
  }
  if (state.trendStart > state.trendEnd) {
    state.trendEnd = state.trendStart;
  }

  startInput.value = state.trendStart != null ? String(state.trendStart) : "";
  endInput.value = state.trendEnd != null ? String(state.trendEnd) : "";
}

function updateTrendCaption() {
  if (!state.hasData) {
    setText("trend-caption", "Set a root directory and click Apply to load data.");
    return;
  }
  if (!state.stats.length) {
    setText("trend-caption", "No statistics detected under the current root.");
    return;
  }
  if (!state.selectedStat) {
    setText("trend-caption", "Select a statistic to draw the raw curve of every module.");
    return;
  }
  let message = `Raw values for ${state.selectedStat}`;
  if (state.selectedSlug) {
    message += ` from ${state.selectedSlug}`;
  }
  if (state.trendStart != null && state.trendEnd != null) {
    if (state.trendStart === state.trendEnd) {
      message += ` at step ${state.trendStart}`;
    } else {
      message += ` spanning steps ${state.trendStart} to ${state.trendEnd}`;
    }
  }
  const meta = state.trendMeta;
  if (meta && meta.total_series) {
    if (meta.sampling_applied) {
      message += ` · showing ${meta.returned_series}/${meta.total_series} series (sampled)`;
    } else if (state.fullDataMode) {
      message += ` · full dataset (${meta.total_series} series)`;
    } else {
      message += ` · ${meta.total_series} series`;
    }
  }
  if (state.trendNeedsRefresh && state.hasData && state.selectedStat) {
    message += " - click Load Trend to refresh";
  }
  setText("trend-caption", `${message}.`);
}

function formatTrendSeriesCountLabel(count) {
  const meta = state.trendMeta;
  if (!meta) {
    return `${count} series`;
  }
  const total = meta.total_series || count;
  if (meta.sampling_applied) {
    return `${meta.returned_series}/${total} series (sampled)`;
  }
  const suffix = state.fullDataMode && total ? " (full)" : "";
  return `${total} series${suffix}`;
}

function updateSourceLabels() {
  const label = state.selectedSlug || "Auto";
  setText("trend-source-label", `Source: ${label}`);
  setText("heatmap-source-label", `Source: ${label}`);
}

function resetDashboardState() {
  state.hasData = false;
  state.steps = [];
  state.stats = [];
  state.modules = [];
  state.slugs = [];
  state.ranks = {};
  state.selectedStat = null;
  state.selectedStep = null;
  state.selectedSlug = null;
  state.trendStart = null;
  state.trendEnd = null;
  state.trendFocusedIndex = null;
  state.trendSeries = [];
  state.trendTailPending = false;
  state.trendMeta = null;
  state.trendNeedsRefresh = false;
  state.heatmapMeta = null;
  state.heatmapRows = [];
  state.heatmapRowsRaw = [];
  state.heatmapTailPending = false;
  state.heatmapNeedsRefresh = false;
  state.heatmapRanks = [];
  state.heatmapScale = null;
  state.moduleOrder = [];
  state.stepTrendFocusedIndex = null;
  teardownHeatmapVirtualization();
  if (state.trendChart) {
    detachTrendBrush(state.trendChart);
    state.trendChart.destroy();
    state.trendChart = null;
  }
  if (state.stepTrendChart) {
    state.stepTrendChart.destroy();
    state.stepTrendChart = null;
  }
  state.stepTrendFocusedIndex = null;
  state.trendViewport = null;
  setText("meta-root", state.rootDir || "Not set");
  setText("meta-steps", "0");
  setText("meta-modules", "0");
  setText("trend-series-count", "0 series");
  updateHeatmapSummary();
  setHeatmapLoading(false);
  resetTrendProgress();
  updateSlugSelect();
  updateTrendRangeInputs();
  updateStatSelect();
  updateHeatmapStepInput();
  updateSourceLabels();
  updateTrendCaption();
  renderTrendLegend(null);
  renderHeatmap(null);
  updateStepTrendSummary();
  renderStepTrendLegend([]);
  renderStepTrendFromHeatmap();

  state.hierarchyEnabled = false;
  state.hierarchyCurrentPath = null;
  state.hierarchyBreadcrumb = [];
  state.hierarchyNodes = [];
  state.hierarchySelectedRanks = [];
  state.hierarchyScope = "descendants";
  state.nodeSearchQuery = "";
  state.nodeSearchLoading = false;
  state.moduleBlacklistQuery = "";
  state.legendFilterQuery = "";
  state.legendFilterSnapshot = null;
  state.trendModules = [];
  if (nodeSearchRefreshTimer !== null) {
    clearTimeout(nodeSearchRefreshTimer);
    nodeSearchRefreshTimer = null;
  }
  if (moduleBlacklistRefreshTimer !== null) {
    clearTimeout(moduleBlacklistRefreshTimer);
    moduleBlacklistRefreshTimer = null;
  }
  if (legendFilterRefreshTimer !== null) {
    clearTimeout(legendFilterRefreshTimer);
    legendFilterRefreshTimer = null;
  }

  const hierarchyToggle = $("hierarchy-toggle");
  if (hierarchyToggle) {
    hierarchyToggle.textContent = "Enable Hierarchy";
    hierarchyToggle.classList.remove("active");
  }
  document.body.classList.remove("hierarchy-active");
  const breadcrumb = $("hierarchy-breadcrumb");
  if (breadcrumb) {
    breadcrumb.hidden = true;
  }
  const panel = $("hierarchy-panel");
  if (panel) {
    panel.hidden = true;
  }
  const hierarchySearchInput = $("hierarchy-search");
  if (hierarchySearchInput) {
    hierarchySearchInput.value = "";
  }
  const moduleBlacklistInput = $("module-blacklist");
  if (moduleBlacklistInput) {
    moduleBlacklistInput.value = "";
  }
  const legendFilterInput = $("legend-filter");
  if (legendFilterInput) {
    legendFilterInput.value = "";
  }
  updateHierarchyControls();
  updateHierarchyBreadcrumb();
  renderHierarchyNodes();

  const emptyTrend = $("trend-empty");
  if (emptyTrend) {
    emptyTrend.textContent = "Set a root directory and click Apply to load data.";
    emptyTrend.hidden = false;
  }
  const emptyHeatmap = $("heatmap-empty");
  if (emptyHeatmap) {
    emptyHeatmap.textContent = "Set a root directory and click Apply to load data.";
    emptyHeatmap.hidden = false;
  }
  const emptyStepTrend = $("step-trend-empty");
  if (emptyStepTrend) {
    emptyStepTrend.textContent = "Set a root directory and click Apply to load data.";
    emptyStepTrend.hidden = false;
  }
  syncSamplingToggle();
}

function markTrendNeedsRefresh() {
  state.trendNeedsRefresh = true;
  updateTrendCaption();
}

function clearTrendNeedsRefresh() {
  state.trendNeedsRefresh = false;
  updateTrendCaption();
}

function markHeatmapNeedsRefresh() {
  state.heatmapNeedsRefresh = true;
  updateHeatmapSummary();
}

function clearHeatmapNeedsRefresh() {
  state.heatmapNeedsRefresh = false;
  updateHeatmapSummary();
}

function renderTrendProgress() {
  const bar = $("trend-progress");
  const fill = $("trend-progress-fill");
  const percentNode = $("trend-progress-percent");
  const text = $("trend-progress-text");
  if (!bar || !fill || !text) {
    return;
  }
  if (!state.trendProgressActive) {
    bar.hidden = true;
    bar.style.display = "none";
    fill.style.width = "0%";
    if (percentNode) percentNode.textContent = "0%";
    text.textContent = "";
    return;
  }
  bar.hidden = false;
  bar.style.display = "flex";
  const percent = Math.max(0, Math.min(100, state.trendProgressPercent || 0));
  fill.style.width = `${percent}%`;
  if (percentNode) {
    percentNode.textContent = `${Math.round(percent)}%`;
  }
  text.textContent = state.trendProgressMessage || "Loading trend…";
}

function resetTrendProgress() {
  state.trendProgressActive = false;
  state.trendProgressPercent = 0;
  state.trendProgressMessage = "";
  if (trendProgressHideTimer) {
    clearTimeout(trendProgressHideTimer);
    trendProgressHideTimer = null;
  }
  renderTrendProgress();
}

function rerenderTrendFromCache() {
  if (!state.trendSeries || !state.trendSeries.length) {
    return;
  }
  renderTrend(
    {
      series: state.trendSeries,
      meta: state.trendMeta,
    },
    { preserveFocus: true }
  );
}

function hasActiveTrendScopeFilters() {
  if (!state.hasData) return false;
  if (nodeSearchQuery().length) return true;
  if (state.hierarchyEnabled) return true;
  return false;
}

async function supplementTrendForCurrentScope(baseParams, requestId, fetchInit) {
  if (requestId !== trendRequestCounter) {
    return;
  }
  if (!hasActiveTrendScopeFilters()) {
    return;
  }
  const allSeries = state.trendSeries || [];
  const visible = trendSeriesForCurrentView(allSeries);
  if (!allSeries.length || visible.length) {
    return;
  }

  try {
    updateTrendProgress(88, "Expanding scope data…");
    const params = new URLSearchParams(buildTrendRequestParams());
    const nodeQuery = nodeSearchQuery();
    if (nodeQuery) {
      params.set("node_query", nodeQuery);
    }
    if (state.hierarchyEnabled) {
      if (state.hierarchyCurrentPath !== null) {
        params.set("hierarchy_path", state.hierarchyCurrentPath);
        params.set("hierarchy_scope", state.hierarchyScope);
      }
      if (state.hierarchySelectedRanks.length) {
        state.hierarchySelectedRanks.forEach((rank) => {
          params.append("ranks", String(rank));
        });
      }
    }
    params.set("limit", String(TREND_SCOPE_TOPK_LIMIT));
    const payload = await jget(`/api/trend?${params.toString()}`, fetchInit);
    if (requestId !== trendRequestCounter) {
      return;
    }
    const session =
      getActiveSession() ||
      snapshotActiveSession() || {
        id: state.activeSessionId || makeSessionId(state.rootDir || "root"),
        rootDir: state.rootDir,
        selectedStat: state.selectedStat,
      };
    const enriched = { ...payload, series: attachRootToSeries(payload?.series || [], session) };
    applyTrendChunk(enriched, { append: true });
  } catch (error) {
    console.warn("Trend scope supplement failed:", error);
  }
}

function startTrendProgress(message) {
  if (trendProgressHideTimer) {
    clearTimeout(trendProgressHideTimer);
    trendProgressHideTimer = null;
  }
  state.trendProgressActive = true;
  state.trendProgressPercent = 5;
  state.trendProgressMessage = message || "Loading trend…";
  renderTrendProgress();
}

function updateTrendProgress(percent, message) {
  if (!state.trendProgressActive) {
    return;
  }
  if (typeof percent === "number" && Number.isFinite(percent)) {
    state.trendProgressPercent = Math.max(0, Math.min(100, percent));
  }
  if (message) {
    state.trendProgressMessage = message;
  }
  renderTrendProgress();
}

function completeTrendProgress(message) {
  if (!state.trendProgressActive) {
    return;
  }
  updateTrendProgress(100, message || "Trend ready");
  const hide = () => {
    state.trendProgressActive = false;
    state.trendProgressPercent = 0;
    state.trendProgressMessage = "";
    renderTrendProgress();
    trendProgressHideTimer = null;
  };
  if (trendProgressHideTimer) {
    clearTimeout(trendProgressHideTimer);
  }
  trendProgressHideTimer = setTimeout(hide, 350);
}

function failTrendProgress(message) {
  if (!state.trendProgressActive) {
    startTrendProgress(message || "Trend load failed");
  } else {
    updateTrendProgress(state.trendProgressPercent || 0, message || "Trend load failed");
  }
  const hide = () => {
    state.trendProgressActive = false;
    state.trendProgressPercent = 0;
    state.trendProgressMessage = "";
    renderTrendProgress();
    trendProgressHideTimer = null;
  };
  if (trendProgressHideTimer) {
    clearTimeout(trendProgressHideTimer);
  }
  trendProgressHideTimer = setTimeout(hide, 900);
}

function updateHeatmapStepInput() {
  const input = $("heatmap-step-input");
  if (!input) return;

  const steps = state.steps || [];
  const disabled = !steps.length;
  input.disabled = disabled;

  if (disabled) {
    state.selectedStep = null;
    input.value = "";
    updateHierarchyControls();
    updateHeatmapSummary();
    return;
  }

  if (state.selectedStep == null || !steps.includes(state.selectedStep)) {
    state.selectedStep = steps[steps.length - 1];
  }
  input.value = String(state.selectedStep);
  updateHierarchyControls();
  updateHeatmapSummary();
}

function updateStepControlVisibility(activeTab) {
  const trendInputs = $("trend-step-inputs");
  const heatmapInputs = $("heatmap-step-inputs");
  if (!trendInputs || !heatmapInputs) return;
  if (activeTab === "heatmap") {
    trendInputs.hidden = true;
    heatmapInputs.hidden = false;
  } else {
    trendInputs.hidden = false;
    heatmapInputs.hidden = true;
  }
}

async function loadConfig() {
  try {
    const cfg = await jget("/api/config");
    state.rootDir = cfg.root_dir || "";
    state.serverRootDir = cfg.root_dir || state.serverRootDir;
    const input = $("root-dir");
    if (input) input.value = state.rootDir;
    syncRootCacheSelection();
  } catch (error) {
    console.warn("Failed to load config:", error);
  }
}

function rootCacheStatusClass(status) {
  if (status === "fresh") return "ready";
  if (status === "stale") return "stale";
  return "missing";
}

function rootCacheStatusLabel(status) {
  if (status === "fresh") return "Ready";
  if (status === "stale") return "Diff needed";
  return "Unavailable";
}

function syncRootCacheSelection() {
  const normalized = normalizePath(state.rootDir);
  const match = (state.rootCache || []).find((entry) => normalizePath(entry.root_dir) === normalized);
  state.selectedRootKey = match ? match.key || null : null;
}

function renderRootCache() {
  const container = $("root-cache-list");
  if (!container) return;
  container.innerHTML = "";
  const entries = state.rootCache || [];
  if (!entries.length) {
    const empty = document.createElement("div");
    empty.className = "root-cache-empty";
    empty.textContent = "No cached roots yet.";
    container.appendChild(empty);
    return;
  }
  entries.forEach((entry) => {
    const statusClass = rootCacheStatusClass(entry.status);
    const button = document.createElement("button");
    button.type = "button";
    button.className = "root-cache-item";
    button.classList.add(statusClass);
    if (entry.key && entry.key === state.selectedRootKey) {
      button.classList.add("selected");
    }
    const header = document.createElement("div");
    header.className = "root-cache-header";
    const pathSpan = document.createElement("span");
    pathSpan.className = "root-cache-path";
    pathSpan.textContent = entry.root_dir;
    const statusSpan = document.createElement("span");
    statusSpan.className = `root-cache-status ${statusClass}`;
    statusSpan.textContent = rootCacheStatusLabel(entry.status);
    header.appendChild(pathSpan);
    header.appendChild(statusSpan);
    const meta = document.createElement("div");
    meta.className = "root-cache-meta";
    const version = Number.isFinite(entry.snapshot_version) ? entry.snapshot_version : 0;
    meta.textContent = `Snapshot v${version} · ${formatTimestamp(entry.last_refreshed)}`;
    button.title = `${rootCacheStatusLabel(entry.status)} · Snapshot v${version}`;
    button.appendChild(header);
    button.appendChild(meta);
    button.addEventListener("click", () => {
      selectRootCache(entry).catch((error) => {
        console.error("Failed to activate cached root:", error);
      });
    });
    container.appendChild(button);
  });
}

async function selectRootCache(entry) {
  if (!entry) return;
  const input = $("root-dir");
  if (input) {
    input.value = entry.root_dir;
  }
  const same = normalizePath(entry.root_dir) === normalizePath(state.rootDir);
  state.rootDir = entry.root_dir;
  state.selectedRootKey = entry.key || null;
  renderRootCache();
  if (same) {
    return;
  }
  await applyRoot();
}

async function loadRootCache(options = {}) {
  const { signal, progress } = options;
  const fetchInit = signal ? { signal } : undefined;

  const runner = async () => {
    try {
      const payload = await jget("/api/root-cache", fetchInit);
      state.rootCache = payload.entries || [];
    } catch (error) {
      console.warn("Failed to load root cache:", error);
      state.rootCache = [];
    }
    syncRootCacheSelection();
    renderRootCache();
  };

    if (progress) {
      await progress.track("cache", runner);
    } else {
      await runner();
    }
  }

function makeSessionId(rootDir) {
  const safeRoot = normalizePath(rootDir || "session");
  return `session-${safeRoot}-${Date.now().toString(36)}-${Math.random().toString(16).slice(2, 8)}`;
}

function findSessionById(id) {
  if (!id) return null;
  return (state.rootSessions || []).find((session) => session.id === id) || null;
}

function findSessionByRoot(rootDir) {
  const normalized = normalizePath(rootDir);
  if (!normalized) return null;
  return (state.rootSessions || []).find((session) => normalizePath(session.rootDir) === normalized) || null;
}

function getActiveSession() {
  if (state.activeSessionId) {
    const byId = findSessionById(state.activeSessionId);
    if (byId) return byId;
  }
  return findSessionByRoot(state.rootDir);
}

function snapshotActiveSession() {
  if (!state.rootDir) return null;
  const normalized = normalizePath(state.rootDir);
  const current = getActiveSession();
  const sessionId =
    current && normalizePath(current.rootDir) === normalized ? current.id : makeSessionId(state.rootDir);
  return {
    id: sessionId,
    rootDir: state.rootDir,
    selectedStat: state.selectedStat,
    selectedSlug: state.selectedSlug,
    selectedStep: state.selectedStep,
    trendStart: state.trendStart,
    trendEnd: state.trendEnd,
    trendViewport: state.trendViewport ? { ...state.trendViewport } : null,
    fullDataMode: state.fullDataMode,
    hierarchyEnabled: state.hierarchyEnabled,
    hierarchyCurrentPath: state.hierarchyCurrentPath,
    hierarchyBreadcrumb: Array.isArray(state.hierarchyBreadcrumb) ? [...state.hierarchyBreadcrumb] : [],
    hierarchyScope: state.hierarchyScope,
    hierarchySelectedRanks: [...(state.hierarchySelectedRanks || [])],
    nodeSearchQuery: state.nodeSearchQuery || "",
    moduleBlacklistQuery: state.moduleBlacklistQuery || "",
    legendFilterQuery: state.legendFilterQuery || "",
    trendSeries: state.trendSeries ? [...state.trendSeries] : [],
    trendMeta: state.trendMeta ? { ...state.trendMeta } : null,
    trendModules: state.trendModules ? [...state.trendModules] : [],
    heatmapRows: state.heatmapRows ? [...state.heatmapRows] : [],
    heatmapRowsRaw: state.heatmapRowsRaw ? [...state.heatmapRowsRaw] : [],
    heatmapMeta: state.heatmapMeta ? { ...state.heatmapMeta } : null,
    heatmapRanks: state.heatmapRanks ? [...state.heatmapRanks] : [],
    heatmapScale: state.heatmapScale ? { ...state.heatmapScale } : null,
  };
}

function upsertSession(session) {
  if (!session) return null;
  const byId = findSessionById(session.id);
  const target = byId || findSessionByRoot(session.rootDir);
  if (target) {
    Object.assign(target, session);
    return target;
  }
  state.rootSessions.push(session);
  return session;
}

function persistActiveSession() {
  const snapshot = snapshotActiveSession();
  if (!snapshot) return null;
  const stored = upsertSession(snapshot);
  state.activeSessionId = stored.id;
  renderRootTabs();
  return stored;
}

function applySessionFilters(session) {
  if (!session) return;
  state.rootDir = session.rootDir;
  const input = $("root-dir");
  if (input) input.value = state.rootDir;

  const validStat = session.selectedStat && state.stats.includes(session.selectedStat);
  state.selectedStat = validStat ? session.selectedStat : null;
  const validSlug = session.selectedSlug && state.slugs.includes(session.selectedSlug);
  state.selectedSlug = validSlug ? session.selectedSlug : null;

  const hasSteps = state.steps && state.steps.length;
  const validStart = hasSteps && session.trendStart != null && state.steps.includes(session.trendStart);
  const validEnd = hasSteps && session.trendEnd != null && state.steps.includes(session.trendEnd);
  if (validStart) state.trendStart = session.trendStart;
  if (validEnd) state.trendEnd = session.trendEnd;

  const validStep = hasSteps && session.selectedStep != null && state.steps.includes(session.selectedStep);
  state.selectedStep = validStep ? session.selectedStep : state.selectedStep;

  state.fullDataMode = !!session.fullDataMode;
  state.trendViewport = session.trendViewport ? { ...session.trendViewport } : null;
  state.hierarchyEnabled = !!session.hierarchyEnabled;
  state.hierarchyCurrentPath = session.hierarchyCurrentPath || null;
  state.hierarchyBreadcrumb = Array.isArray(session.hierarchyBreadcrumb) ? [...session.hierarchyBreadcrumb] : [];
  state.hierarchyScope = session.hierarchyScope || state.hierarchyScope;
  state.hierarchySelectedRanks = [...(session.hierarchySelectedRanks || [])];
  state.nodeSearchQuery = session.nodeSearchQuery || "";
  state.moduleBlacklistQuery = session.moduleBlacklistQuery || "";
  state.legendFilterQuery = session.legendFilterQuery || "";
  state.legendFilterSnapshot = null;

  updateSlugSelect();
  updateTrendRangeInputs();
  updateStatSelect();
  updateHeatmapStepInput();
  updateSourceLabels();
  updateTrendCaption();
  updateHierarchyControls();
  renderHierarchyNodes();
  updateHierarchyBreadcrumb();
  syncSamplingToggle();
  const legendFilterInput = $("legend-filter");
  if (legendFilterInput) {
    legendFilterInput.value = state.legendFilterQuery || "";
  }
}

function applySessionCaches(session) {
  if (!session) return;
  const hasTrend = Array.isArray(session.trendSeries) && session.trendSeries.length;
  state.trendSeries = hasTrend ? [...session.trendSeries] : [];
  state.trendModules = hasTrend ? [...(session.trendModules || [])] : [];
  state.trendMeta = hasTrend ? session.trendMeta || null : null;
  if (hasTrend) {
    renderTrend({ series: state.trendSeries, meta: state.trendMeta }, { preserveFocus: true });
  } else {
    renderTrend(null);
    markTrendNeedsRefresh();
  }

  const rawRows =
    Array.isArray(session.heatmapRowsRaw) && session.heatmapRowsRaw.length
      ? session.heatmapRowsRaw
      : Array.isArray(session.heatmapRows)
        ? session.heatmapRows
        : [];
  const hasHeatmap = rawRows.length > 0;
  state.heatmapRowsRaw = rawRows.slice();
  state.heatmapRanks = session.heatmapRanks || [];
  state.heatmapMeta = session.heatmapMeta || null;
  if (hasHeatmap) {
    syncModuleOrderWithRows(state.heatmapRowsRaw);
    applyModuleBlacklistToHeatmap();
  } else {
    renderHeatmap(null);
    markHeatmapNeedsRefresh();
  }
}

async function ensureServerRoot(rootDir, fetchInit) {
  if (normalizePath(state.serverRootDir) === normalizePath(rootDir)) {
    return;
  }
  await jpost("/api/config/update", { root_dir: rootDir }, fetchInit);
  state.serverRootDir = rootDir;
}

async function activateSession(session, options = {}) {
  if (!session) return;
  const { fetchInit } = options;
  state.activeSessionId = session.id;
  renderRootTabs();
  syncRootCacheSelection();
  try {
    await ensureServerRoot(session.rootDir, fetchInit);
    await loadOverview({ cascade: false, ...(options || {}) });
    applySessionFilters(session);
    applySessionCaches(session);
  } catch (error) {
    console.error("Failed to activate session:", error);
    alert(error.message);
  } finally {
    renderRootTabs();
  }
}

async function switchRootTab(sessionId) {
  if (sessionId === state.activeSessionId) {
    return;
  }
  persistActiveSession();
  const target = findSessionById(sessionId);
  if (!target) return;
  await activateSession(target);
}

function toggleCompareSession(sessionId) {
  if (!sessionId || sessionId === state.activeSessionId) {
    return;
  }
  const set = new Set(state.compareSessionIds || []);
  if (set.has(sessionId)) {
    set.delete(sessionId);
  } else {
    set.add(sessionId);
  }
  state.compareSessionIds = Array.from(set);
  renderRootTabs();
  markTrendNeedsRefresh();
}

function renderRootTabs() {
  const container = $("root-tab-list");
  if (!container) return;
  container.innerHTML = "";
  const sessions = state.rootSessions || [];
  if (!sessions.length) {
    const empty = document.createElement("div");
    empty.className = "root-tab-empty";
    empty.textContent = "Apply a root to create a tab.";
    container.appendChild(empty);
    return;
  }
  sessions.forEach((session) => {
    const wrapper = document.createElement("div");
    wrapper.className = "root-tab";
    if (session.id === state.activeSessionId) {
      wrapper.classList.add("active");
    }
    const button = document.createElement("button");
    button.type = "button";
    button.className = "root-tab-main";
    const label = session.rootDir
      ? session.rootDir.split(/[\\\\/]/).filter(Boolean).pop() || session.rootDir
      : "Untitled";
    button.textContent = label;
    button.title = session.rootDir || "Root tab";
    button.addEventListener("click", () => {
      switchRootTab(session.id).catch((error) => console.error("Switch tab failed:", error));
    });
    wrapper.appendChild(button);

    if (session.id !== state.activeSessionId) {
      const compareToggle = document.createElement("button");
      compareToggle.type = "button";
      compareToggle.className = "root-tab-compare";
      const activeCompare = (state.compareSessionIds || []).includes(session.id);
      compareToggle.dataset.active = activeCompare ? "true" : "false";
      compareToggle.textContent = activeCompare ? "Comparing" : "Compare";
      compareToggle.title = activeCompare ? "Remove from compare" : "Add to compare";
      compareToggle.addEventListener("click", (event) => {
        event.stopPropagation();
        toggleCompareSession(session.id);
      });
      wrapper.appendChild(compareToggle);
    } else {
      const activeBadge = document.createElement("span");
      activeBadge.className = "root-tab-badge";
      activeBadge.textContent = "Active";
      wrapper.appendChild(activeBadge);
    }

    container.appendChild(wrapper);
  });
}

function setupRootTabBar() {
  renderRootTabs();
}

async function loadOverview(options = {}) {
  const { signal, progress, cascade = true } = options;
  const fetchInit = signal ? { signal } : undefined;
  state.hasData = false;
  const fetchOverview = () => jget("/api/overview", fetchInit);
  const overview = progress ? await progress.track("overview", fetchOverview) : await fetchOverview();
  state.rootDir = overview.root_dir || "";
  state.serverRootDir = overview.root_dir || state.serverRootDir;
  state.steps = overview.steps || [];
  state.stats = overview.stats || [];
  state.modules = overview.modules || [];
  state.slugs = overview.sources || [];
  state.ranks = overview.ranks || {};
  if (state.selectedSlug && !state.slugs.includes(state.selectedSlug)) {
    state.selectedSlug = null;
  }
  if (state.steps.length) {
    state.trendStart = state.steps[0];
    state.trendEnd = state.steps[state.steps.length - 1];
  } else {
    state.trendStart = null;
    state.trendEnd = null;
  }
  const input = $("root-dir");
  if (input) input.value = state.rootDir;
  state.hasData = true;
  updateMetadata(overview);
  updateSlugSelect();
  updateTrendRangeInputs();
  updateStatSelect();
  updateHeatmapStepInput();
  updateSourceLabels();
  updateTrendCaption();
  markTrendNeedsRefresh();
  markHeatmapNeedsRefresh();
  if (cascade) {
    const downstream = { signal, progress };
    await loadRootCache(downstream);
  }
}

function buildTrendRequestParams() {
  const params = new URLSearchParams({ stat: state.selectedStat });
  if (state.trendStart != null) {
    params.set("min_step", String(state.trendStart));
  }
  if (state.trendEnd != null) {
    params.set("max_step", String(state.trendEnd));
  }
  const viewportRange = getTrendViewportRangeForRequest();
  if (viewportRange.min != null) {
    params.set("viewport_min_step", String(Math.floor(viewportRange.min)));
  }
  if (viewportRange.max != null) {
    params.set("viewport_max_step", String(Math.ceil(viewportRange.max)));
  }
  const pixelWidth = measureTrendPixelWidth();
  if (pixelWidth > 0) {
    params.set("pixel_width", String(pixelWidth));
  }
  if (state.selectedSlug) {
    params.set("slug", state.selectedSlug);
  }
  if (state.fullDataMode) {
    params.set("full", "1");
  }
  const nodeQuery = nodeSearchQuery();
  if (nodeQuery) {
    params.set("node_query", nodeQuery);
  }
  if (state.hierarchyEnabled) {
    if (state.hierarchyCurrentPath !== null) {
      params.set("hierarchy_path", state.hierarchyCurrentPath);
      params.set("hierarchy_scope", state.hierarchyScope);
    }
    if (state.hierarchySelectedRanks.length) {
      state.hierarchySelectedRanks.forEach((rank) => {
        params.append("ranks", String(rank));
      });
    }
  }
  return params;
}

function rootLabelFromPath(rootDir) {
  if (!rootDir) return "root";
  const parts = String(rootDir).split(/[\\\\/]/).filter(Boolean);
  if (!parts.length) return rootDir;
  return parts[parts.length - 1];
}

function buildTrendParamsFromSession(session) {
  if (!session || !session.selectedStat) return null;
  const params = new URLSearchParams({ stat: session.selectedStat });
  if (session.trendStart != null) {
    params.set("min_step", String(session.trendStart));
  }
  if (session.trendEnd != null) {
    params.set("max_step", String(session.trendEnd));
  }
  if (session.trendViewport && Number.isFinite(session.trendViewport.min) && Number.isFinite(session.trendViewport.max)) {
    params.set("viewport_min_step", String(Math.floor(session.trendViewport.min)));
    params.set("viewport_max_step", String(Math.ceil(session.trendViewport.max)));
  }
  if (session.selectedSlug) {
    params.set("slug", session.selectedSlug);
  }
  if (session.fullDataMode) {
    params.set("full", "1");
  }
  if (session.nodeSearchQuery) {
    params.set("node_query", session.nodeSearchQuery);
  }
  if (session.hierarchyEnabled) {
    if (session.hierarchyCurrentPath) {
      params.set("hierarchy_path", session.hierarchyCurrentPath);
      params.set("hierarchy_scope", session.hierarchyScope || "descendants");
    }
    if (Array.isArray(session.hierarchySelectedRanks)) {
      session.hierarchySelectedRanks.forEach((rank) => params.append("ranks", String(rank)));
    }
  }
  return params;
}

function attachRootToSeries(series, session) {
  const rootId = session?.id || null;
  const rootLabel = rootLabelFromPath(session?.rootDir || "");
  return (Array.isArray(series) ? series : []).map((item) => ({
    ...item,
    rootId,
    rootLabel,
  }));
}

function buildHeatmapRequestParams() {
  const params = new URLSearchParams({
    step: String(state.selectedStep),
    stat: state.selectedStat,
  });
  if (state.selectedSlug) {
    params.set("slug", state.selectedSlug);
  }
  if (state.fullDataMode) {
    params.set("full", "1");
  }
  const nodeQuery = nodeSearchQuery();
  if (nodeQuery) {
    params.set("node_query", nodeQuery);
  }
  if (state.hierarchyEnabled) {
    if (state.hierarchyCurrentPath !== null) {
      params.set("hierarchy_path", state.hierarchyCurrentPath);
      params.set("hierarchy_scope", state.hierarchyScope);
    }
    if (state.hierarchySelectedRanks.length) {
      state.hierarchySelectedRanks.forEach((rank) => {
        params.append("ranks", String(rank));
      });
    }
  }
  return params;
}

async function loadTrend(options = {}) {
  const { signal, progress } = options;
  const fetchInit = signal ? { signal } : undefined;
  const empty = $("trend-empty");
  const runner = async () => {
    let activeSession = null;
    if (!state.hasData) {
      state.trendMeta = null;
      state.trendModules = [];
      state.trendSeries = [];
      renderHierarchyNodes();
      resetTrendProgress();
      if (empty) {
        empty.textContent = "Set a root directory and click Apply to load data.";
        empty.hidden = false;
      }
      if (state.trendChart) {
        state.trendChart.destroy();
        state.trendChart = null;
      }
      setText("trend-series-count", "0 series");
      renderTrendLegend(null);
      updateTrendCaption();
      return;
    }
    if (!state.selectedStat) {
      state.trendMeta = null;
      state.trendModules = [];
      state.trendSeries = [];
      renderHierarchyNodes();
      resetTrendProgress();
      if (empty) empty.hidden = false;
      if (state.trendChart) {
        state.trendChart.destroy();
        state.trendChart = null;
      }
      setText("trend-series-count", "0 series");
      updateTrendCaption();
      renderTrendLegend(null);
      return;
    }
    try {
      const baseParams = buildTrendRequestParams();
      if (!baseParams) {
        return;
      }
      activeSession =
        getActiveSession() ||
        snapshotActiveSession() || {
          id: state.activeSessionId || makeSessionId(state.rootDir || "root"),
          rootDir: state.rootDir,
          selectedStat: state.selectedStat,
        };
      startTrendProgress("Requesting trend data...");
      clearTrendNeedsRefresh();
      const requestId = ++trendRequestCounter;
      state.trendSeries = [];
      state.trendTailPending = false;
      updateTrendProgress(25, "Fetching trend data...");
      const topParams = new URLSearchParams(baseParams);
      topParams.set("limit", String(TREND_TOPK_LIMIT));
      const payload = await jget(`/api/trend?${topParams.toString()}`, fetchInit);
      if (requestId !== trendRequestCounter) {
        return;
      }
      updateTrendProgress(60, "Processing trend data...");
      const enrichedTop = { ...payload, series: attachRootToSeries(payload?.series || [], activeSession) };
      applyTrendChunk(enrichedTop, { append: false });
      updateTrendProgress(80, "Rendering trend chart...");
      if (payload?.meta?.has_more) {
        const nextOffset = Number.isFinite(payload.meta.next_offset)
          ? Number(payload.meta.next_offset)
          : state.trendSeries.length;
        state.trendTailPending = true;
        updateTrendProgress(85, "Loading remaining modules...");
        await startTrendTailFetch(baseParams, nextOffset, requestId, fetchInit, activeSession);
      } else {
        state.trendTailPending = false;
        completeTrendProgress("Trend ready");
      }
      persistActiveSession();
      const comparePayloads = await fetchCompareSeries(activeSession, fetchInit);
      if (comparePayloads.length) {
        const merged = [...state.trendSeries];
        comparePayloads.forEach((entry) => {
          if (entry && Array.isArray(entry.series)) {
            merged.push(...entry.series);
          }
        });
        const compareIds = comparePayloads.map((entry) => entry.sessionId).filter(Boolean);
        state.trendSeries = merged;
        state.trendMeta = {
          ...(state.trendMeta || {}),
          compare_roots: compareIds,
          returned_series: merged.length,
        };
        renderTrend({ series: merged, meta: state.trendMeta });
      }
    } catch (error) {
      markTrendNeedsRefresh();
      failTrendProgress("Trend load failed");
      console.error(error);
      state.trendMeta = null;
      state.trendModules = [];
      state.trendSeries = [];
      state.trendTailPending = false;
      renderHierarchyNodes();
      if (empty) {
        empty.textContent = error.message;
        empty.hidden = false;
      }
      if (state.trendChart) {
        state.trendChart.destroy();
        state.trendChart = null;
      }
      setText("trend-series-count", "0 series");
      renderTrendLegend(null);
      updateTrendCaption();
    } finally {
      if (activeSession && activeSession.rootDir) {
        try {
          await ensureServerRoot(activeSession.rootDir, fetchInit);
          state.serverRootDir = activeSession.rootDir;
        } catch (restoreError) {
          console.warn("Failed to restore active root after trend load", restoreError);
        }
      }
    }
  };

  if (progress) {
    await progress.track("trend", runner);
  } else {
    await runner();
  }
}

function applyTrendChunk(payload, options = {}) {
  const { append = false } = options;
  const chunk = Array.isArray(payload?.series) ? payload.series : [];
  if (append && state.trendSeries.length) {
    state.trendSeries = state.trendSeries.concat(chunk);
  } else {
    state.trendSeries = chunk.slice();
  }
  const meta = { ...(payload?.meta || {}) };
  meta.returned_series = state.trendSeries.length;
  state.trendMeta = meta;
  renderTrend(
    {
      ...(payload || {}),
      series: state.trendSeries,
      meta,
    },
    { preserveFocus: append }
  );
}

async function startTrendTailFetch(baseParams, offset, requestId, fetchInit, session) {
  let nextOffset = Math.max(0, Number.isFinite(offset) ? Number(offset) : 0);
  try {
    while (requestId === trendRequestCounter) {
      if (nextOffset <= state.trendSeries.length) {
        await delay(LAZY_FETCH_DELAY_MS);
      }
      const params = new URLSearchParams(baseParams);
      if (nextOffset > 0) {
        params.set("offset", String(nextOffset));
      }
      params.set("limit", String(TREND_TAIL_CHUNK));
      const payload = await jget(`/api/trend?${params.toString()}`, fetchInit);
      if (requestId !== trendRequestCounter) {
        return;
      }
      const chunk = Array.isArray(payload?.series) ? payload.series : [];
      if (!chunk.length) {
        state.trendMeta = {
          ...(state.trendMeta || {}),
          ...(payload?.meta || {}),
          returned_series: state.trendSeries.length,
        };
        break;
      }
      const enriched = session ? { ...payload, series: attachRootToSeries(chunk, session) } : payload;
      applyTrendChunk(enriched, { append: true });
      updateTrendProgress(Math.min(95, (state.trendProgressPercent || 85) + 2), "Loading remaining modules...");
      if (!payload?.meta?.has_more) {
        break;
      }
      nextOffset = Number.isFinite(payload.meta?.next_offset)
        ? Number(payload.meta.next_offset)
        : nextOffset + chunk.length;
    }
  } catch (error) {
    if (requestId === trendRequestCounter) {
      console.warn("Trend tail fetch failed:", error);
      failTrendProgress("Trend load failed");
    }
  } finally {
    if (requestId === trendRequestCounter) {
      state.trendTailPending = false;
      if (state.trendMeta) {
        state.trendMeta = {
          ...state.trendMeta,
          has_more: false,
          next_offset: null,
          returned_series: state.trendSeries.length,
        };
      }
      updateTrendCaption();
      setText("trend-series-count", formatTrendSeriesCountLabel(state.trendSeries.length));
      if (!state.trendTailPending) {
        completeTrendProgress("Trend ready");
      }
    }
  }
}

async function fetchTrendForSession(session, fetchInit) {
  if (!session || !session.rootDir || !session.selectedStat) {
    return null;
  }
  const params = buildTrendParamsFromSession(session);
  if (!params) return null;
  params.set("limit", String(TREND_TOPK_LIMIT));
  await ensureServerRoot(session.rootDir, fetchInit);
  const payload = await jget(`/api/trend?${params.toString()}`, fetchInit);
  const series = attachRootToSeries(payload?.series || [], session);
  return { ...payload, series, sessionId: session.id };
}

async function fetchCompareSeries(activeSession, fetchInit) {
  if (!state.compareSessionIds || !state.compareSessionIds.length) {
    return [];
  }
  const results = [];
  for (const sessionId of state.compareSessionIds) {
    const session = findSessionById(sessionId);
    if (!session || !session.selectedStat) continue;
    if (activeSession && session.selectedStat !== activeSession.selectedStat) {
      continue;
    }
    try {
      const payload = await fetchTrendForSession(session, fetchInit);
      if (payload && Array.isArray(payload.series)) {
        results.push(payload);
      }
    } catch (error) {
      console.warn("Compare fetch failed for session", session?.rootDir, error);
    }
  }
  return results;
}

function detachTrendBrush(chart) {
  if (!chart || !chart.$brush) return;
  const handlers = chart.$brush.handlers || {};
  const canvas = chart.$brush.canvas;
  if (canvas && handlers.pointerdown) {
    canvas.removeEventListener("pointerdown", handlers.pointerdown);
  }
  if (canvas && handlers.pointermove) {
    canvas.removeEventListener("pointermove", handlers.pointermove);
  }
  if (canvas && handlers.pointerup) {
    canvas.removeEventListener("pointerup", handlers.pointerup);
  }
  if (canvas && handlers.pointercancel) {
    canvas.removeEventListener("pointercancel", handlers.pointercancel);
  }
  if (canvas && handlers.pointerleave) {
    canvas.removeEventListener("pointerleave", handlers.pointerleave);
  }
  if (canvas && handlers.dblclick) {
    canvas.removeEventListener("dblclick", handlers.dblclick);
  }
  chart.$brush = null;
}

function computeTrendYBounds(chart, minX, maxX) {
  if (!chart) {
    return { yMin: undefined, yMax: undefined };
  }
  let yMin = Number.POSITIVE_INFINITY;
  let yMax = Number.NEGATIVE_INFINITY;
  chart.data.datasets.forEach((dataset) => {
    if (dataset._trendRole === "nonFinite") {
      return;
    }
    (dataset.data || []).forEach((point) => {
      if (!point) return;
      const x = typeof point.x === "number" ? point.x : Array.isArray(point) ? Number(point[0]) : undefined;
      const y = typeof point.y === "number" ? point.y : Array.isArray(point) ? Number(point[1]) : undefined;
      if (!Number.isFinite(x) || !Number.isFinite(y)) return;
      if (x < Math.min(minX, maxX) || x > Math.max(minX, maxX)) return;
      if (y < yMin) yMin = y;
      if (y > yMax) yMax = y;
    });
  });
  if (!Number.isFinite(yMin) || !Number.isFinite(yMax)) {
    return { yMin: undefined, yMax: undefined };
  }
  const span = yMax - yMin;
  const padding = span === 0 ? Math.max(1, Math.abs(yMax) * 0.1 || 1) : span * 0.08;
  return { yMin: yMin - padding, yMax: yMax + padding };
}

function applyTrendViewport(chart, viewport) {
  if (!chart) return;
  const xScale = chart.options.scales.x || (chart.options.scales.x = {});
  const yScale = chart.options.scales.y || (chart.options.scales.y = {});
  if (!viewport) {
    xScale.min = undefined;
    xScale.max = undefined;
    yScale.min = undefined;
    yScale.max = undefined;
    chart.update("none");
    return;
  }
  const { min, max } = viewport;
  let { yMin, yMax } = viewport;
  if (!Number.isFinite(yMin) || !Number.isFinite(yMax)) {
    const computed = computeTrendYBounds(chart, min, max);
    yMin = computed.yMin;
    yMax = computed.yMax;
  }
  xScale.min = min;
  xScale.max = max;
  if (Number.isFinite(yMin) && Number.isFinite(yMax)) {
    yScale.min = yMin;
    yScale.max = yMax;
  } else {
    yScale.min = undefined;
    yScale.max = undefined;
  }
  chart.update("none");
}

function attachTrendBrush(chart) {
  if (!chart) return;
  const canvas = chart.canvas;
  const brush = {
    dragging: false,
    startX: 0,
    currentX: 0,
    canvas,
    handlers: {},
    pointerId: null,
  };
  chart.$brush = brush;

  const chartArea = () => chart.chartArea || { left: 0, right: 0, top: 0, bottom: 0 };

  const clampX = (x) => {
    const area = chartArea();
    return Math.min(Math.max(x, area.left), area.right);
  };

  const getRelativePosition = (event) => {
    const rect = canvas.getBoundingClientRect();
    return {
      x: event.clientX - rect.left,
      y: event.clientY - rect.top,
    };
  };

  const startDrag = (event) => {
    const button = event.button ?? 0;
    if (button !== 0 && button !== undefined) {
      return;
    }
    const pos = getRelativePosition(event);
    const area = chartArea();
    if (pos.x < area.left || pos.x > area.right || pos.y < area.top || pos.y > area.bottom) {
      return;
    }
    if (event.preventDefault) {
      event.preventDefault();
    }
    brush.pointerId = event.pointerId ?? null;
    if (brush.pointerId != null && canvas.setPointerCapture) {
      try {
        canvas.setPointerCapture(brush.pointerId);
      } catch (err) {
        console.warn("Failed to set pointer capture:", err);
      }
    }
    brush.dragging = true;
    brush.startX = clampX(pos.x);
    brush.currentX = brush.startX;
    if (chart.tooltip) {
      chart.tooltip.setActiveElements([], { x: 0, y: 0 });
      chart.update("none");
    } else {
      chart.draw();
    }
  };

  const moveDrag = (event) => {
    if (!brush.dragging) return;
    if (brush.pointerId != null && event.pointerId != null && event.pointerId !== brush.pointerId) {
      return;
    }
    brush.currentX = clampX(getRelativePosition(event).x);
    chart.draw();
  };

  const endDrag = (event) => {
    if (!brush.dragging) return;
    if (brush.pointerId != null && event.pointerId != null && event.pointerId !== brush.pointerId) {
      return;
    }
    brush.dragging = false;
    if (brush.pointerId != null && canvas.releasePointerCapture) {
      try {
        canvas.releasePointerCapture(brush.pointerId);
      } catch (err) {
        console.warn("Failed to release pointer capture:", err);
      }
    }
    brush.pointerId = null;
    brush.currentX = clampX(getRelativePosition(event).x);
    const width = Math.abs(brush.currentX - brush.startX);
    chart.draw();
    if (width < 4) {
      brush.startX = 0;
      brush.currentX = 0;
      return;
    }
    const xScale = chart.scales.x;
    if (!xScale || typeof xScale.getValueForPixel !== "function") {
      return;
    }
    const leftPixel = Math.min(brush.startX, brush.currentX);
    const rightPixel = Math.max(brush.startX, brush.currentX);
    const minValue = xScale.getValueForPixel(leftPixel);
    const maxValue = xScale.getValueForPixel(rightPixel);
    if (!Number.isFinite(minValue) || !Number.isFinite(maxValue) || minValue === maxValue) {
      return;
    }
    const viewport = { min: Math.min(minValue, maxValue), max: Math.max(minValue, maxValue) };
    const yBounds = computeTrendYBounds(chart, viewport.min, viewport.max);
    viewport.yMin = yBounds.yMin;
    viewport.yMax = yBounds.yMax;
    state.trendViewport = viewport;
    applyTrendViewport(chart, viewport);
    requestTrendViewportReload();
    brush.startX = 0;
    brush.currentX = 0;
  };

  const resetViewport = () => {
    state.trendViewport = null;
    applyTrendViewport(chart, null);
    requestTrendViewportReload();
  };

  brush.handlers.pointerdown = startDrag;
  brush.handlers.pointermove = moveDrag;
  brush.handlers.pointerup = endDrag;
  brush.handlers.pointercancel = endDrag;
  brush.handlers.pointerleave = (event) => {
    if (!brush.dragging) return;
    moveDrag(event);
  };
  brush.handlers.dblclick = resetViewport;

  canvas.addEventListener("pointerdown", startDrag, { passive: false });
  canvas.addEventListener("pointermove", moveDrag, { passive: true });
  canvas.addEventListener("pointerup", endDrag, { passive: true });
  canvas.addEventListener("pointercancel", endDrag, { passive: true });
  canvas.addEventListener("pointerleave", brush.handlers.pointerleave, { passive: true });
  canvas.addEventListener("dblclick", resetViewport);
}

function applyTrendHighlight(chart) {
  if (!chart || !chart.data || !Array.isArray(chart.data.datasets)) {
    return;
  }
  const focusIndex = state.trendFocusedIndex;
  const datasets = chart.data.datasets;
  const lineCount = datasets.filter((dataset) => dataset._trendRole !== "nonFinite").length;
  const hasFocus =
    Number.isInteger(focusIndex) &&
    focusIndex >= 0 &&
    focusIndex < lineCount &&
    chart.isDatasetVisible(focusIndex);
  datasets.forEach((dataset, index) => {
    if (dataset._trendRole === "nonFinite") {
      return;
    }
    const baseColor = dataset._baseColor || dataset.borderColor || "#38bdf8";
    dataset._baseColor = baseColor;
    if (hasFocus && index !== focusIndex) {
      dataset.borderColor = TREND_FOCUS_DIM_COLOR;
      dataset.borderWidth = TREND_FOCUS_DIM_WIDTH;
      dataset.borderDash = TREND_FOCUS_DIM_DASH;
      dataset.pointRadius = 0;
    } else {
      dataset.borderColor = baseColor;
      dataset.borderWidth = hasFocus && index === focusIndex ? TREND_FOCUS_ACTIVE_WIDTH : 2;
      dataset.borderDash = [];
      dataset.pointRadius = hasFocus && index === focusIndex ? 1.5 : 0;
    }
  });
  chart.update();
}

function applyLegendFilter(chart) {
  if (!chart || !chart.data || !Array.isArray(chart.data.datasets)) {
    return;
  }
  const tokens = legendFilterTokens();
  const lineDatasets = chart.data.datasets.filter((dataset) => dataset._trendRole !== "nonFinite");
  const lineCount = lineDatasets.length;
  if (!tokens.length) {
    if (Array.isArray(state.legendFilterSnapshot) && state.legendFilterSnapshot.length === lineCount) {
      lineDatasets.forEach((_dataset, idx) => {
        const visible = !!state.legendFilterSnapshot[idx];
        chart.setDatasetVisibility(idx, visible);
        const markerIndex = idx + lineCount;
        if (markerIndex < chart.data.datasets.length) {
          chart.setDatasetVisibility(markerIndex, visible);
        }
      });
      chart.update("none");
    }
    state.legendFilterSnapshot = null;
    return;
  }
  if (!Array.isArray(state.legendFilterSnapshot) || state.legendFilterSnapshot.length !== lineCount) {
    state.legendFilterSnapshot = lineDatasets.map((_dataset, idx) => chart.isDatasetVisible(idx));
  }
  lineDatasets.forEach((dataset, idx) => {
    const match = isLegendMatch(dataset.label || "", tokens);
    chart.setDatasetVisibility(idx, match);
    const markerIndex = idx + lineCount;
    if (markerIndex < chart.data.datasets.length) {
      chart.setDatasetVisibility(markerIndex, match);
    }
  });
  chart.update("none");
}

function renderTrendLegend(chart) {
  const container = $("trend-legend");
  if (!container) return;
  container.innerHTML = "";
  if (!chart || !chart.data || !chart.data.datasets.length) {
    state.trendFocusedIndex = null;
    container.hidden = true;
    return;
  }

  const filterTokens = legendFilterTokens();
  const entries = chart.data.datasets
    .map((dataset, index) => ({ dataset, index }))
    .filter((entry) => entry.dataset._trendRole !== "nonFinite");
  const lineCount = entries.length;

  entries.forEach(({ dataset, index }) => {
    const entry = document.createElement("div");
    entry.className = "trend-legend-entry";
    if (filterTokens.length && !isLegendMatch(dataset.label || "", filterTokens)) {
      entry.classList.add("filtered-out");
    }

    const button = document.createElement("button");
    button.type = "button";
    button.className = "legend-toggle";
    button.dataset.index = String(index);
    const visible = chart.isDatasetVisible(index);
    button.dataset.active = visible ? "true" : "false";
    button.setAttribute("aria-pressed", visible ? "true" : "false");

    const swatch = document.createElement("span");
    swatch.className = "swatch";
    swatch.style.backgroundColor = dataset._baseColor || dataset.borderColor;
    button.appendChild(swatch);

    const label = document.createElement("span");
    label.className = "label";
    label.textContent = dataset.label;
    button.appendChild(label);
    button.title = dataset.label || "";

    button.addEventListener("click", () => {
      const currentlyVisible = chart.isDatasetVisible(index);
      const nextVisible = !currentlyVisible;
      chart.setDatasetVisibility(index, nextVisible);
      const markerIndex = index + lineCount;
      if (markerIndex < chart.data.datasets.length) {
        chart.setDatasetVisibility(markerIndex, nextVisible);
      }
      if (!nextVisible && state.trendFocusedIndex === index) {
        state.trendFocusedIndex = null;
      }
      applyTrendHighlight(chart);
      renderTrendLegend(chart);
    });

    entry.appendChild(button);

    const focusButton = document.createElement("button");
    focusButton.type = "button";
    focusButton.className = "legend-focus";
    const isFocused = state.trendFocusedIndex === index;
    focusButton.dataset.focused = isFocused ? "true" : "false";
    focusButton.setAttribute("aria-pressed", isFocused ? "true" : "false");
    focusButton.textContent = "Focus";
    focusButton.title = isFocused ? "Clear highlight" : "Highlight only this series";

    focusButton.addEventListener("click", (event) => {
      event.preventDefault();
      event.stopPropagation();
      const nextFocused = state.trendFocusedIndex === index ? null : index;
      state.trendFocusedIndex = nextFocused;
      if (nextFocused != null && !chart.isDatasetVisible(nextFocused)) {
        chart.setDatasetVisibility(nextFocused, true);
        const markerIndex = nextFocused + lineCount;
        if (markerIndex < chart.data.datasets.length) {
          chart.setDatasetVisibility(markerIndex, true);
        }
      }
      applyTrendHighlight(chart);
      renderTrendLegend(chart);
    });

    entry.appendChild(focusButton);
    container.appendChild(entry);
  });

  container.hidden = false;
}

function buildTrendModulePresentation(series) {
  const modules = new Map();
  (Array.isArray(series) ? series : []).forEach((item) => {
    if (!item || !item.module) return;
    const key = item.rootId ? `${item.rootId}::${item.module}` : item.module;
    let entry = modules.get(key);
    if (!entry) {
      entry = {
        module: item.module,
        rootLabel: item.rootLabel || null,
        ranks: new Set(),
        count: 0,
      };
      modules.set(key, entry);
    }
    if (Number.isFinite(item.rank)) {
      entry.ranks.add(item.rank);
    }
    entry.count += 1;
  });
  return Array.from(modules.values())
    .map((entry) => {
      const ranks = Array.from(entry.ranks).sort((a, b) => a - b);
      let rankLabel = "No rank data";
      if (ranks.length === 1) {
        rankLabel = `Rank ${ranks[0]}`;
      } else if (ranks.length > 1) {
        rankLabel = `Ranks ${ranks.join(", ")}`;
      }
      return {
        module: entry.module,
        path: entry.module,
        ranks,
        count: entry.count,
        rankLabel,
      };
    })
    .sort((a, b) => a.module.localeCompare(b.module));
}

function normalizeTrendPoint(raw) {
  if (Array.isArray(raw)) {
    const step = Number(raw[0]);
    const value = raw.length > 1 ? raw[1] : null;
    const flag = raw.length > 2 ? raw[2] : null;
    return { step, value, flag };
  }
  if (raw && typeof raw === "object") {
    const step = Number(raw.step);
    const value = raw.value ?? null;
    const flag = raw.flags?.non_finite ?? raw.non_finite ?? null;
    return { step, value, flag };
  }
  return null;
}

function computeNonFiniteRuns(steps, minRunLength) {
  const sorted = Array.from(steps)
    .map((step) => Number(step))
    .filter((step) => Number.isFinite(step))
    .sort((a, b) => a - b);
  if (!sorted.length) {
    return [];
  }
  const runs = [];
  let start = sorted[0];
  let prev = sorted[0];
  let count = 1;
  for (let i = 1; i < sorted.length; i += 1) {
    const step = sorted[i];
    if (step === prev + 1) {
      count += 1;
      prev = step;
      continue;
    }
    if (count >= minRunLength) {
      runs.push({ start, end: prev, count });
    }
    start = step;
    prev = step;
    count = 1;
  }
  if (count >= minRunLength) {
    runs.push({ start, end: prev, count });
  }
  return runs;
}

function buildTrendSeriesPoints(points, nonFiniteSteps) {
  const linePoints = [];
  const markerPoints = [];
  (Array.isArray(points) ? points : []).forEach((raw) => {
    const parsed = normalizeTrendPoint(raw);
    if (!parsed) return;
    const step = Number(parsed.step);
    if (!Number.isFinite(step)) return;
    let value = parsed.value;
    let flag = parsed.flag;
    if (typeof flag === "object" && flag?.non_finite) {
      flag = flag.non_finite;
    }
    if (value != null && !Number.isFinite(value)) {
      value = null;
    }
    if (value == null) {
      linePoints.push({ x: step, y: null, _nonFinite: flag || null });
      if (flag) {
        markerPoints.push({ x: step, y: 0.5, _nonFinite: flag });
        if (nonFiniteSteps) {
          nonFiniteSteps.add(step);
        }
      }
    } else {
      linePoints.push({ x: step, y: Number(value) });
    }
  });
  return { linePoints, markerPoints };
}

function renderTrend(payload, options = {}) {
  const { preserveFocus = false } = options;
  const empty = $("trend-empty");
  const allSeries = Array.isArray(payload?.series) ? payload.series : [];
  state.trendModules = buildTrendModulePresentation(allSeries);
  state.trendMeta = payload?.meta || null;
  if (!preserveFocus) {
    state.trendFocusedIndex = null;
  } else if (
    state.trendFocusedIndex != null &&
    (state.trendFocusedIndex < 0 || state.trendFocusedIndex >= allSeries.length)
  ) {
    state.trendFocusedIndex = null;
  }

  const series = trendSeriesForCurrentView(allSeries);
  setText("trend-series-count", formatTrendSeriesCountLabel(series.length));
  updateTrendCaption();
  if (payload?.meta?.non_finite_events) {
    console.info("Trend non-finite events:", payload.meta.non_finite_events);
  }
  if (!series.length) {
    renderHierarchyNodes();
    if (empty) empty.hidden = false;
    if (state.trendChart) {
      detachTrendBrush(state.trendChart);
      state.trendChart.destroy();
      state.trendChart = null;
    }
    state.trendViewport = null;
    renderTrendLegend(null);
    return;
  }
  if (empty) empty.hidden = true;
  let globalMinStep = Number.POSITIVE_INFINITY;
  let globalMaxStep = Number.NEGATIVE_INFINITY;
  series.forEach((item) => {
    (item.points || []).forEach((raw) => {
      const parsed = normalizeTrendPoint(raw);
      if (!parsed) return;
      const step = Number(parsed.step);
      if (!Number.isFinite(step)) return;
      if (step < globalMinStep) globalMinStep = step;
      if (step > globalMaxStep) globalMaxStep = step;
    });
  });
  if (!Number.isFinite(globalMinStep) || !Number.isFinite(globalMaxStep)) {
    globalMinStep = 0;
    globalMaxStep = 0;
  }
  if (state.trendViewport) {
    let { min, max } = state.trendViewport;
    if (!Number.isFinite(min) || !Number.isFinite(max) || min === max) {
      state.trendViewport = null;
    } else {
      min = Math.max(globalMinStep, Math.min(min, globalMaxStep));
      max = Math.min(globalMaxStep, Math.max(max, globalMinStep));
      if (min >= max) {
        state.trendViewport = null;
      } else {
        state.trendViewport = { ...state.trendViewport, min, max, yMin: undefined, yMax: undefined };
      }
    }
  }
  const ctx = $("trend-chart").getContext("2d");
  const nonFiniteSteps = new Set();
  const lineDatasets = series.map((item, idx) => {
    const color = palette(idx);
    const rootLabel = item.rootLabel ? `[${item.rootLabel}] ` : "";
    const label = `${rootLabel}${item.module} (rank ${item.rank})`;
    const { linePoints, markerPoints } = buildTrendSeriesPoints(item.points || [], nonFiniteSteps);
    return {
      label,
      data: linePoints,
      borderColor: color,
      backgroundColor: "transparent",
      borderWidth: 2,
      pointRadius: 0,
      tension: 0,
      _baseColor: color,
      _trendRole: "line",
      _seriesIndex: idx,
      _markerPoints: markerPoints,
      _markerLabel: label,
    };
  });
  const markerDatasets = lineDatasets.map((dataset, idx) => {
    const markerPoints = dataset._markerPoints || [];
    const hasMarkers = markerPoints.length > 0;
    return {
      label: `${dataset._markerLabel} non-finite`,
      data: markerPoints,
      yAxisID: "nonFinite",
      showLine: false,
      borderColor: TREND_NONFINITE_MARKER,
      backgroundColor: TREND_NONFINITE_MARKER,
      borderWidth: 1,
      pointRadius: hasMarkers ? 4 : 0,
      pointHoverRadius: hasMarkers ? 5 : 0,
      pointStyle: "crossRot",
      _trendRole: "nonFinite",
      _seriesIndex: idx,
      _sourceLabel: dataset._markerLabel,
    };
  });
  const datasets = lineDatasets.concat(markerDatasets);
  const nonFiniteRuns = computeNonFiniteRuns(nonFiniteSteps, TREND_NONFINITE_RUN_MIN);
  if (state.trendChart) {
    detachTrendBrush(state.trendChart);
    state.trendChart.destroy();
  }
  if (!trendSelectionPluginRegistered && typeof Chart !== "undefined") {
    Chart.register(trendNonFinitePlugin, trendSelectionPlugin);
    trendSelectionPluginRegistered = true;
  }
  state.trendChart = new Chart(ctx, {
    type: "line",
    data: { datasets },
    options: {
      responsive: true,
      maintainAspectRatio: false,
      interaction: { mode: "nearest", intersect: false },
      scales: {
        x: {
          type: "linear",
          title: { display: true, text: "Step", color: "#94a3b8" },
          ticks: { color: "#94a3b8" },
          grid: { color: "rgba(148, 163, 184, 0.15)" },
          min: state.trendViewport ? state.trendViewport.min : undefined,
          max: state.trendViewport ? state.trendViewport.max : undefined,
        },
        y: {
          title: { display: true, text: state.selectedStat || "", color: "#94a3b8" },
          ticks: { color: "#94a3b8" },
          grid: { color: "rgba(148, 163, 184, 0.15)" },
          min: state.trendViewport ? state.trendViewport.yMin : undefined,
          max: state.trendViewport ? state.trendViewport.yMax : undefined,
        },
        nonFinite: {
          display: false,
          min: 0,
          max: 1,
        },
      },
      plugins: {
        legend: {
          display: false,
        },
        tooltip: {
          callbacks: {
            label(context) {
              const { label } = context.dataset;
              if (context.dataset._trendRole === "nonFinite") {
                const flag = context.raw?._nonFinite;
                let valueLabel = "non-finite";
                if (flag === "nan") valueLabel = "NaN";
                if (flag === "inf") valueLabel = "+Inf";
                if (flag === "-inf") valueLabel = "-Inf";
                const source = context.dataset._sourceLabel || label;
                return `${source}: ${valueLabel}`;
              }
              const value = formatNumber(context.parsed.y);
              return `${label}: ${value}`;
            },
            afterBody(contexts) {
              const context = contexts?.[0];
              if (context?.dataset?._trendRole === "nonFinite") {
                return "Reason: non-finite value";
              }
              return undefined;
            },
          },
        },
        trendSelection: {},
        trendNonFinite: {
          runs: nonFiniteRuns,
        },
      },
    },
  });
  if (state.trendChart?.canvas) {
    state.trendChart.canvas.style.cursor = "crosshair";
  }
  attachTrendBrush(state.trendChart);
  applyTrendViewport(state.trendChart, state.trendViewport);
  applyLegendFilter(state.trendChart);
  applyTrendHighlight(state.trendChart);
  renderTrendLegend(state.trendChart);
  renderHierarchyNodes();
}

async function loadHeatmap(options = {}) {
  const { signal, progress } = options;
  const fetchInit = signal ? { signal } : undefined;
  const empty = $("heatmap-empty");

  const runner = async () => {
    if (!state.hasData) {
      state.heatmapMeta = null;
      state.heatmapRows = [];
      state.heatmapRowsRaw = [];
      state.heatmapTailPending = false;
      renderHeatmap(null);
      if (empty) {
        empty.textContent = "Set a root directory and click Apply to load data.";
        empty.hidden = false;
      }
      setHeatmapLoading(false);
      return;
    }
    if (!state.selectedStat || state.selectedStep == null) {
      state.heatmapMeta = null;
      state.heatmapRows = [];
      state.heatmapRowsRaw = [];
      state.heatmapTailPending = false;
      if (empty) empty.hidden = false;
      renderHeatmap(null);
      setHeatmapLoading(false);
      return;
    }
    const baseParams = buildHeatmapRequestParams();
    const requestId = ++heatmapRequestCounter;
    state.heatmapRows = [];
    state.heatmapRowsRaw = [];
    state.heatmapTailPending = false;
    setHeatmapLoading(true, "Loading heatmap...", "initial");
    try {
      clearHeatmapNeedsRefresh();
      const topParams = new URLSearchParams(baseParams);
      topParams.set("limit", String(HEATMAP_TOPK_LIMIT));
      const payload = await jget(`/api/heatmap?${topParams.toString()}`, fetchInit);
      if (requestId !== heatmapRequestCounter) {
        return;
      }
      applyHeatmapChunk(payload, { append: false });
      if (payload?.meta?.has_more) {
        const nextOffset = Number.isFinite(payload.meta.next_offset)
          ? Number(payload.meta.next_offset)
          : state.heatmapRowsRaw.length;
        state.heatmapTailPending = true;
        startHeatmapTailFetch(baseParams, nextOffset, requestId, fetchInit);
      } else {
        state.heatmapTailPending = false;
        setHeatmapLoading(false);
      }
    } catch (error) {
      if (requestId !== heatmapRequestCounter) {
        return;
      }
      markHeatmapNeedsRefresh();
      console.error(error);
      state.heatmapMeta = null;
      state.heatmapRows = [];
      state.heatmapRowsRaw = [];
      state.heatmapTailPending = false;
      renderHeatmap(null);
      if (empty) {
        empty.textContent = error.message;
        empty.hidden = false;
      }
      setHeatmapLoading(false);
    }
  };

  if (progress) {
    await progress.track("heatmap", runner);
  } else {
    await runner();
  }
}

function applyHeatmapChunk(payload, options = {}) {
  const { append = false } = options;
  const rows = Array.isArray(payload?.rows) ? payload.rows : [];
  const rawMerged = append && state.heatmapRowsRaw.length ? state.heatmapRowsRaw.concat(rows) : rows.slice();
  state.heatmapRowsRaw = rawMerged;
  syncModuleOrderWithRows(rawMerged);
  const blacklistTokens = moduleBlacklistTokens();
  let merged = filterRowsByModuleBlacklist(rawMerged, blacklistTokens);
  merged = applyModuleOrder(merged);
  state.heatmapRows = merged;
  const meta = { ...(payload?.meta || {}) };
  meta.returned_rows = state.heatmapRows.length;
  state.heatmapMeta = meta;
  renderHeatmap({
    ...(payload || {}),
    rows: state.heatmapRows,
    meta,
  });
}

async function startHeatmapTailFetch(baseParams, offset, requestId, fetchInit) {
  let nextOffset = Math.max(0, Number.isFinite(offset) ? Number(offset) : 0);
  try {
    while (requestId === heatmapRequestCounter) {
      if (nextOffset <= state.heatmapRowsRaw.length) {
        await delay(LAZY_FETCH_DELAY_MS);
      }
      const params = new URLSearchParams(baseParams);
      if (nextOffset > 0) {
        params.set("offset", String(nextOffset));
      }
      params.set("limit", String(HEATMAP_TAIL_CHUNK));
      const payload = await jget(`/api/heatmap?${params.toString()}`, fetchInit);
      if (requestId !== heatmapRequestCounter) {
        return;
      }
      const rows = Array.isArray(payload?.rows) ? payload.rows : [];
      if (!rows.length) {
        state.heatmapMeta = {
          ...(state.heatmapMeta || {}),
          ...(payload?.meta || {}),
          returned_rows: state.heatmapRows.length,
        };
        break;
      }
      applyHeatmapChunk(payload, { append: true });
      if (!payload?.meta?.has_more) {
        break;
      }
      nextOffset = Number.isFinite(payload.meta?.next_offset)
        ? Number(payload.meta.next_offset)
        : nextOffset + rows.length;
    }
  } catch (error) {
    if (requestId === heatmapRequestCounter) {
      console.warn("Heatmap tail fetch failed:", error);
    }
  } finally {
    if (requestId === heatmapRequestCounter) {
      state.heatmapTailPending = false;
      setHeatmapLoading(false);
      if (state.heatmapMeta) {
        state.heatmapMeta = {
          ...state.heatmapMeta,
          has_more: false,
          next_offset: null,
          returned_rows: state.heatmapRows.length,
        };
      }
      updateHeatmapSummary();
    }
  }
}

function syncModuleOrderWithRows(rows) {
  if (!Array.isArray(rows) || !rows.length) {
    return;
  }
  if (!Array.isArray(state.moduleOrder)) {
    state.moduleOrder = [];
  }
  if (!state.moduleOrder.length) {
    state.moduleOrder = rows.map((row) => String(row.module));
    return;
  }
  const known = new Set(state.moduleOrder);
  rows.forEach((row) => {
    const name = String(row.module);
    if (!known.has(name)) {
      state.moduleOrder.push(name);
      known.add(name);
    }
  });
}

function applyModuleOrder(rows) {
  if (!Array.isArray(rows) || !rows.length) {
    return [];
  }
  if (!state.moduleOrder || !state.moduleOrder.length) {
    return rows.slice();
  }
  const index = new Map();
  state.moduleOrder.forEach((name, idx) => {
    index.set(name, idx);
  });
  const withPosition = rows.map((row, idx) => ({ row, idx }));
  withPosition.sort((a, b) => {
    const aOrder = index.has(a.row.module) ? index.get(a.row.module) : Number.POSITIVE_INFINITY;
    const bOrder = index.has(b.row.module) ? index.get(b.row.module) : Number.POSITIVE_INFINITY;
    if (aOrder !== bOrder) {
      return aOrder - bOrder;
    }
    return a.idx - b.idx;
  });
  return withPosition.map((item) => item.row);
}

function moveModuleOrderByName(sourceName, targetName, placeAfter = false) {
  if (!sourceName || !targetName || sourceName === targetName) {
    return;
  }
  if (!state.heatmapRows.length) {
    return;
  }
  syncModuleOrderWithRows(state.heatmapRows);
  const order = Array.isArray(state.moduleOrder) ? state.moduleOrder.slice() : [];
  const sourceIndex = order.indexOf(sourceName);
  const targetIndex = order.indexOf(targetName);
  if (sourceIndex === -1 || targetIndex === -1) {
    return;
  }
  const focusedName =
    state.stepTrendFocusedIndex != null &&
    state.stepTrendFocusedIndex >= 0 &&
    state.stepTrendFocusedIndex < state.heatmapRows.length
      ? String(state.heatmapRows[state.stepTrendFocusedIndex].module)
      : null;
  order.splice(sourceIndex, 1);
  let insertIndex = targetIndex + (placeAfter ? 1 : 0);
  if (sourceIndex < targetIndex) {
    insertIndex -= 1;
  }
  order.splice(insertIndex, 0, sourceName);
  state.moduleOrder = order;
  state.heatmapRows = applyModuleOrder(state.heatmapRows);
  if (focusedName) {
    const nextIndex = state.heatmapRows.findIndex((row) => String(row.module) === focusedName);
    state.stepTrendFocusedIndex = nextIndex >= 0 ? nextIndex : null;
  }
  rerenderHeatmapFromCache();
  renderStepTrendFromHeatmap();
}

function updateModuleNameList(rows) {
  const list = $("module-name-list");
  if (!list) return;
  list.innerHTML = "";
  const safeRows = Array.isArray(rows) ? rows : [];
  const limit = 500;
  for (let idx = 0; idx < safeRows.length && idx < limit; idx += 1) {
    const row = safeRows[idx];
    if (!row || !row.module) continue;
    const option = document.createElement("option");
    option.value = String(row.module);
    list.appendChild(option);
  }
}

function rerenderHeatmapFromCache() {
  if (!state.heatmapRows || !state.heatmapRows.length) {
    renderHeatmap(null);
    return;
  }
  renderHeatmap({
    rows: state.heatmapRows,
    ranks: state.heatmapRanks,
    meta: state.heatmapMeta || null,
  });
}

function averageStepRowValue(values) {
  if (!Array.isArray(values) || !values.length) {
    return null;
  }
  let sum = 0;
  let count = 0;
  values.forEach((value) => {
    if (Number.isFinite(value)) {
      sum += value;
      count += 1;
    }
  });
  if (!count) {
    return null;
  }
  return sum / count;
}

function buildStepTrendSeries(rows) {
  const labels = [];
  const data = [];
  rows.forEach((row) => {
    labels.push(String(row.module));
    data.push(averageStepRowValue(row.values || []));
  });
  return { labels, data };
}

function renderStepTrendLegend(rows) {
  const legend = $("step-trend-legend");
  if (!legend) return;
  if (!Array.isArray(rows) || !rows.length) {
    legend.innerHTML = "";
    legend.hidden = true;
    return;
  }
  legend.hidden = false;
  legend.innerHTML = "";
  const clearDropIndicators = () => {
    legend.querySelectorAll(".legend-entry").forEach((node) => {
      delete node.dataset.dragOver;
      delete node.dataset.drop;
    });
  };
  const clearDragState = () => {
    legend.querySelectorAll(".legend-entry").forEach((node) => {
      delete node.dataset.dragOver;
      delete node.dataset.drop;
      node.classList.remove("dragging");
    });
  };
  rows.forEach((row, idx) => {
    const entry = document.createElement("button");
    entry.type = "button";
    entry.className = "legend-entry";
    entry.dataset.focused = state.stepTrendFocusedIndex === idx ? "true" : "false";
    entry.setAttribute("draggable", "true");
    entry.title = "Drag to reorder";
    entry.addEventListener("click", () => {
      state.stepTrendFocusedIndex = state.stepTrendFocusedIndex === idx ? null : idx;
      renderStepTrendLegend(rows);
      renderStepTrendFromHeatmap();
    });
    entry.addEventListener("dragstart", (event) => {
      entry.classList.add("dragging");
      if (event.dataTransfer) {
        event.dataTransfer.effectAllowed = "move";
        event.dataTransfer.setData("text/plain", String(row.module));
      }
    });
    entry.addEventListener("dragend", () => {
      clearDragState();
    });
    entry.addEventListener("dragover", (event) => {
      event.preventDefault();
      clearDropIndicators();
      const rect = entry.getBoundingClientRect();
      const isAfter = event.clientY - rect.top > rect.height / 2;
      entry.dataset.dragOver = "true";
      entry.dataset.drop = isAfter ? "after" : "before";
      if (event.dataTransfer) {
        event.dataTransfer.dropEffect = "move";
      }
    });
    entry.addEventListener("dragleave", () => {
      delete entry.dataset.dragOver;
      delete entry.dataset.drop;
    });
    entry.addEventListener("drop", (event) => {
      event.preventDefault();
      const sourceName = event.dataTransfer?.getData("text/plain");
      const targetName = String(row.module);
      const placeAfter = entry.dataset.drop === "after";
      clearDragState();
      moveModuleOrderByName(sourceName, targetName, placeAfter);
    });

    const dot = document.createElement("span");
    dot.className = "legend-dot";
    entry.appendChild(dot);

    const label = document.createElement("span");
    label.className = "legend-label";
    label.textContent = String(row.module);
    entry.appendChild(label);

    const value = document.createElement("span");
    value.className = "legend-value";
    const avg = averageStepRowValue(row.values || []);
    value.textContent = avg == null ? "--" : formatNumber(avg);
    entry.appendChild(value);

    legend.appendChild(entry);
  });
}

function updateStepTrendSummary() {
  const node = $("step-trend-summary");
  if (!node) return;
  if (state.selectedStep == null) {
    node.textContent = "No step selected";
    return;
  }
  const count = state.heatmapRows?.length || 0;
  node.textContent = `Step ${state.selectedStep} - ${count} modules`;
}

function renderStepTrendFromHeatmap() {
  const canvas = $("step-trend-chart");
  const empty = $("step-trend-empty");
  if (!canvas) return;
  const hasRows = Array.isArray(state.heatmapRows) && state.heatmapRows.length > 0;
  const canRender = state.selectedStep != null && state.selectedStat && hasRows;
  if (!canRender) {
    if (state.stepTrendChart) {
      state.stepTrendChart.destroy();
      state.stepTrendChart = null;
    }
    updateStepTrendSummary();
    if (empty) {
      empty.textContent = state.hasData
        ? "No step data available."
        : "Set a root directory and click Apply to load data.";
      empty.hidden = false;
    }
    renderStepTrendLegend([]);
    return;
  }
  if (empty) empty.hidden = true;
  const { labels, data } = buildStepTrendSeries(state.heatmapRows);
  const focusedIndex =
    state.stepTrendFocusedIndex != null &&
    state.stepTrendFocusedIndex >= 0 &&
    state.stepTrendFocusedIndex < data.length
      ? state.stepTrendFocusedIndex
      : null;
  if (state.stepTrendChart) {
    state.stepTrendChart.destroy();
  }
  const ctx = canvas.getContext("2d");
  state.stepTrendChart = new Chart(ctx, {
    type: "line",
    data: {
      labels,
      datasets: [
        {
          label: `Step ${state.selectedStep}`,
          data,
          borderColor: STEP_TREND_LINE_COLOR,
          backgroundColor: "transparent",
          borderWidth: 2,
          pointRadius: (context) => (context.dataIndex === focusedIndex ? 5 : 2),
          pointHoverRadius: 6,
          tension: 0,
          spanGaps: true,
        },
      ],
    },
    options: {
      responsive: true,
      maintainAspectRatio: false,
      interaction: { mode: "nearest", intersect: false },
      scales: {
        x: {
          type: "category",
          title: { display: false },
          ticks: { display: false },
          grid: { color: "rgba(148, 163, 184, 0.15)" },
        },
        y: {
          title: { display: true, text: state.selectedStat || "", color: "#94a3b8" },
          ticks: { color: "#94a3b8" },
          grid: { color: "rgba(148, 163, 184, 0.15)" },
        },
      },
      plugins: {
        legend: { display: false },
        tooltip: {
          callbacks: {
            title(contexts) {
              return contexts?.[0]?.label || "";
            },
            label(context) {
              const value = Number.isFinite(context.parsed.y)
                ? formatNumber(context.parsed.y)
                : "--";
              return `${state.selectedStat}: ${value}`;
            },
          },
        },
      },
    },
  });
  updateStepTrendSummary();
  renderStepTrendLegend(state.heatmapRows);
}

function renderHeatmap(payload) {
  const table = $("heatmap-table");
  const empty = $("heatmap-empty");
  if (!table) return;
  const head = table.querySelector("thead");
  const body = table.querySelector("tbody");
  if (!head || !body) return;

  const hasRows = payload && Array.isArray(payload.rows) && payload.rows.length;
  if (!hasRows) {
    state.heatmapMeta = payload?.meta || null;
    state.heatmapRows = [];
    state.heatmapRanks = payload?.ranks || [];
    state.heatmapScale = null;
    head.innerHTML = "";
    body.innerHTML = "";
    teardownHeatmapVirtualization();
    if (empty) {
      empty.textContent = payload ? "No heatmap data for the selected step." : "No heatmap data.";
      empty.hidden = false;
    }
    updateModuleNameList([]);
    updateHeatmapSummary();
    renderStepTrendFromHeatmap();
    return;
  }

  if (state.stepTrendFocusedIndex != null) {
    const nextMax = (payload.rows || []).length - 1;
    if (state.stepTrendFocusedIndex > nextMax) {
      state.stepTrendFocusedIndex = null;
    }
  }

  state.heatmapMeta = payload.meta || null;
  syncModuleOrderWithRows(payload.rows || []);
  state.heatmapRows = applyModuleOrder(payload.rows || []);
  state.heatmapRanks = payload.ranks || [];
  state.heatmapScale = computeHeatmapScale(state.heatmapRows);
  if (empty) empty.hidden = true;
  updateModuleNameList(state.heatmapRows);

  head.innerHTML = "";
  const headerRow = document.createElement("tr");
  const moduleTh = document.createElement("th");
  moduleTh.textContent = "Module";
  headerRow.appendChild(moduleTh);
  state.heatmapRanks.forEach((rank) => {
    const th = document.createElement("th");
    th.textContent = `Rank ${rank}`;
    headerRow.appendChild(th);
  });
  head.appendChild(headerRow);

  const virtualized = shouldVirtualizeHeatmap();
  if (virtualized) {
    setupHeatmapVirtualization();
    updateHeatmapVirtualSlice(true);
  } else {
    teardownHeatmapVirtualization();
    body.innerHTML = "";
    body.appendChild(buildHeatmapRowsSlice(0, state.heatmapRows.length));
  }
  updateHeatmapSummary();
  renderStepTrendFromHeatmap();
}

function computeHeatmapScale(rows) {
  let min = Number.POSITIVE_INFINITY;
  let max = Number.NEGATIVE_INFINITY;
  rows.forEach((row) => {
    (row.values || []).forEach((value) => {
      if (typeof value === "number" && Number.isFinite(value)) {
        if (value < min) min = value;
        if (value > max) max = value;
      }
    });
  });
  if (!Number.isFinite(min) || !Number.isFinite(max)) {
    min = 0;
    max = 1;
  }
  const denom = max - min || 1;
  return { min, max, denom };
}

function buildHeatmapRowsSlice(start, end) {
  const fragment = document.createDocumentFragment();
  for (let idx = start; idx < end; idx += 1) {
    const row = state.heatmapRows[idx];
    if (!row) continue;
    fragment.appendChild(buildHeatmapRow(row));
  }
  return fragment;
}

function buildHeatmapRow(row) {
  const tr = document.createElement("tr");
  tr.className = "data-row";
  const moduleCell = document.createElement("td");
  moduleCell.className = "module";
  moduleCell.textContent = row.module;
  tr.appendChild(moduleCell);
  const ranks = state.heatmapRanks || [];
  const scale = state.heatmapScale || { min: 0, denom: 1 };
  ranks.forEach((rank, idx) => {
    const td = document.createElement("td");
    const value = row.values ? row.values[idx] : undefined;
    if (value == null) {
      td.classList.add("empty");
      td.textContent = "--";
    } else {
      const ratio = (value - scale.min) / scale.denom;
      td.style.backgroundColor = mixColor(ratio);
      td.style.color = contrastColor(ratio);
      td.textContent = formatNumber(value);
      td.title = `${row.module} · ${value}`;
    }
    tr.appendChild(td);
  });
  return tr;
}

function shouldVirtualizeHeatmap() {
  if (!state.fullDataMode) return false;
  if (!state.heatmapRows.length) return false;
  if (!state.heatmapMeta || state.heatmapMeta.sampling_applied) return false;
  const total = state.heatmapMeta.total_rows || state.heatmapRows.length;
  return total >= HEATMAP_VIRTUAL_THRESHOLD;
}

function teardownHeatmapVirtualization() {
  const wrapper = document.querySelector(".heatmap-wrapper");
  if (wrapper && state.heatmapVirtual.scrollHandler) {
    wrapper.removeEventListener("scroll", state.heatmapVirtual.scrollHandler);
  }
  state.heatmapVirtual = {
    enabled: false,
    rowHeight: HEATMAP_ROW_HEIGHT,
    visibleStart: 0,
    visibleEnd: 0,
    scrollHandler: null,
  };
  if (wrapper) {
    wrapper.scrollTop = 0;
  }
}

function setupHeatmapVirtualization() {
  const wrapper = document.querySelector(".heatmap-wrapper");
  if (!wrapper) return;
  if (state.heatmapVirtual.scrollHandler) {
    wrapper.removeEventListener("scroll", state.heatmapVirtual.scrollHandler);
  }
  state.heatmapVirtual.enabled = true;
  state.heatmapVirtual.rowHeight = HEATMAP_ROW_HEIGHT;
  state.heatmapVirtual.visibleStart = -1;
  state.heatmapVirtual.visibleEnd = -1;
  const handler = () => updateHeatmapVirtualSlice();
  state.heatmapVirtual.scrollHandler = handler;
  wrapper.addEventListener("scroll", handler, { passive: true });
  wrapper.scrollTop = 0;
  updateHeatmapVirtualSlice(true);
}

function updateHeatmapVirtualSlice(force = false) {
  if (!state.heatmapVirtual.enabled) return;
  const wrapper = document.querySelector(".heatmap-wrapper");
  const table = $("heatmap-table");
  if (!wrapper || !table) return;
  const total = state.heatmapRows.length;
  if (!total) return;
  const rowHeight = state.heatmapVirtual.rowHeight || HEATMAP_ROW_HEIGHT;
  const viewport = wrapper.clientHeight || 1;
  const start = Math.max(0, Math.floor(wrapper.scrollTop / rowHeight) - HEATMAP_VIRTUAL_BUFFER);
  const visibleCount = Math.ceil(viewport / rowHeight) + HEATMAP_VIRTUAL_BUFFER * 2;
  const end = Math.min(total, start + visibleCount);
  if (!force && start === state.heatmapVirtual.visibleStart && end === state.heatmapVirtual.visibleEnd) {
    return;
  }
  state.heatmapVirtual.visibleStart = start;
  state.heatmapVirtual.visibleEnd = end;
  const body = table.querySelector("tbody");
  if (!body) return;
  body.innerHTML = "";
  body.appendChild(createHeatmapSpacer(start));
  body.appendChild(buildHeatmapRowsSlice(start, end));
  body.appendChild(createHeatmapSpacer(total - end));
  const firstRow = body.querySelector("tr.data-row");
  if (firstRow) {
    const measured = firstRow.getBoundingClientRect().height;
    if (Number.isFinite(measured) && measured > 0) {
      state.heatmapVirtual.rowHeight = measured;
    }
  }
}

function createHeatmapSpacer(rowCount) {
  const tr = document.createElement("tr");
  tr.className = "heatmap-spacer";
  const td = document.createElement("td");
  td.colSpan = (state.heatmapRanks?.length || 0) + 1;
  const height = Math.max(0, rowCount) * (state.heatmapVirtual.rowHeight || HEATMAP_ROW_HEIGHT);
  td.style.height = `${height}px`;
  td.style.border = "none";
  td.textContent = "";
  tr.appendChild(td);
  return tr;
}

function updateHeatmapSummary() {
  if (state.selectedStep == null) {
    setText("heatmap-summary", "No step selected");
    updateStepTrendSummary();
    return;
  }
  let summary = `Step ${state.selectedStep}`;
  const meta = state.heatmapMeta;
  if (meta) {
    const total = meta.total_rows || state.heatmapRows.length;
    if (meta.sampling_applied && total) {
      summary += ` · showing ${meta.returned_rows}/${total} modules (sampled)`;
    } else if (state.fullDataMode && total) {
      summary += ` · ${total} modules`;
    } else if (meta.returned_rows) {
      summary += ` · ${meta.returned_rows} modules`;
    }
  } else if (state.heatmapRows.length) {
    summary += ` · ${state.heatmapRows.length} modules`;
  } else {
    summary += " · no modules";
  }
  if (state.heatmapVirtual.enabled) {
    summary += " · virtual scroll";
  }
  if (state.heatmapNeedsRefresh && state.hasData && state.selectedStat && state.selectedStep != null) {
    summary += " - click Load Heatmap to refresh";
  }
  setText("heatmap-summary", summary);
  updateStepTrendSummary();
}

function syncSamplingToggle() {
  const toggle = $("sampling-toggle");
  if (!toggle) return;
  const next = !!state.fullDataMode;
  toggle.checked = next;
  toggle.setAttribute("aria-checked", next ? "true" : "false");
  const label = $("sampling-toggle-text");
  if (label) {
    label.textContent = next ? "Full data (virtual scroll)" : "Sampling enabled";
  }
}

async function applyRoot() {
  const input = $("root-dir");
  if (!input) return;
  const root = input.value.trim();
  if (!root) {
    alert("Please enter a root directory.");
    return;
  }
  const progress = startApplyProgress();
  const fetchInit = progress ? { signal: progress.signal } : undefined;
  try {
    persistActiveSession();
    const applyRequest = () => ensureServerRoot(root, fetchInit);
    if (progress) await progress.track("apply", applyRequest);
    else await applyRequest();

    state.rootDir = root;
    resetDashboardState();
    const overviewOptions = progress ? { signal: progress.signal, progress, cascade: false } : { cascade: false };
    await loadOverview(overviewOptions);
    const session = snapshotActiveSession();
    if (session) {
      upsertSession(session);
      state.activeSessionId = session.id;
    }
    const trackedOptions = progress ? { signal: progress.signal, progress } : {};
    await loadRootCache(trackedOptions);
    renderRootTabs();
    if (progress) progress.finish();
  } catch (error) {
    if (progress && (progress.cancelled || progress.isAbortError(error))) {
      console.info("Apply cancelled");
    } else {
      alert(error.message);
    }
  } finally {
    if (progress) progress.finish();
  }
}

async function refreshIndex() {
  const btn = $("refresh-index");
  if (!state.hasData) {
    alert("Apply a root directory before reindexing.");
    return;
  }
  if (btn) btn.disabled = true;
  try {
    await jpost("/api/reindex", {});
    await loadOverview();
  } catch (error) {
    alert(error.message);
  } finally {
    if (btn) btn.disabled = false;
  }
}

function attachEvents() {
  const statSelect = $("stat-select");
  const slugSelect = $("slug-select");
  const trendStartInput = $("trend-start-input");
  const trendEndInput = $("trend-end-input");
  const heatmapStepInput = $("heatmap-step-input");
  const trendRefreshButton = $("trend-refresh");
  const heatmapRefreshButton = $("heatmap-refresh");
  const legendFilterInput = $("legend-filter");
  const rootButton = $("apply-root");
  const refreshButton = $("refresh-index");

  if (statSelect) {
    statSelect.addEventListener("change", (event) => {
      if (!state.hasData) return;
      const value = event.target.value;
      state.selectedStat = value || null;
      updateTrendCaption();
      markTrendNeedsRefresh();
      markHeatmapNeedsRefresh();
    });
  }

  if (slugSelect) {
    slugSelect.addEventListener("change", async (event) => {
      if (!state.hasData) return;
      const value = event.target.value;
      state.selectedSlug = value || null;
      updateSourceLabels();
      updateTrendCaption();
      if (state.hierarchyEnabled) {
        await navigateToHierarchyRoot();
      } else {
        markTrendNeedsRefresh();
        markHeatmapNeedsRefresh();
      }
    });
  }

  const samplingToggle = $("sampling-toggle");
  if (samplingToggle) {
    samplingToggle.checked = state.fullDataMode;
    samplingToggle.addEventListener("change", (event) => {
      state.fullDataMode = event.target.checked;
      syncSamplingToggle();
      updateTrendCaption();
      updateHeatmapSummary();
      if (!state.hasData) {
        return;
      }
      markTrendNeedsRefresh();
      markHeatmapNeedsRefresh();
    });
  }

  if (trendStartInput) {
    trendStartInput.addEventListener("change", (event) => {
      if (!state.hasData) return;
      const raw = event.target.value;
      const parsed = raw === "" ? null : Number(raw);
      state.trendStart = normalizeStepValue(parsed, state.steps);
      if (state.trendEnd != null && state.trendStart != null && state.trendStart > state.trendEnd) {
        state.trendEnd = state.trendStart;
      }
      updateTrendRangeInputs();
      updateTrendCaption();
      markTrendNeedsRefresh();
    });
  }

  if (trendEndInput) {
    trendEndInput.addEventListener("change", (event) => {
      if (!state.hasData) return;
      const raw = event.target.value;
      const parsed = raw === "" ? null : Number(raw);
      state.trendEnd = normalizeStepValue(parsed, state.steps);
      if (state.trendStart != null && state.trendEnd != null && state.trendEnd < state.trendStart) {
        state.trendStart = state.trendEnd;
      }
      updateTrendRangeInputs();
      updateTrendCaption();
      markTrendNeedsRefresh();
    });
  }

  if (heatmapStepInput) {
    heatmapStepInput.addEventListener("change", async (event) => {
      if (!state.hasData) return;
      const raw = event.target.value;
      const parsed = raw === "" ? null : Number(raw);
      state.selectedStep = normalizeStepValue(parsed, state.steps);
      updateHeatmapStepInput();
      if (state.hierarchyEnabled) {
        await navigateToHierarchyRoot();
      } else {
        markHeatmapNeedsRefresh();
      }
    });
  }

  if (trendRefreshButton) {
    trendRefreshButton.addEventListener("click", () => {
      void loadTrend();
    });
  }

  if (heatmapRefreshButton) {
    heatmapRefreshButton.addEventListener("click", () => {
      void loadHeatmap();
    });
  }

  if (legendFilterInput) {
    legendFilterInput.addEventListener("input", (event) => {
      state.legendFilterQuery = event.target.value || "";
      scheduleLegendFilterRefresh(false);
    });
  }

  if (rootButton) {
    rootButton.addEventListener("click", applyRoot);
  }

  if (refreshButton) {
    refreshButton.addEventListener("click", refreshIndex);
  }
}

/* Sidebar Toggle Functionality */
function setupSidebarToggle() {
  const sidebarToggle = $("sidebar-toggle");
  const sidebar = document.querySelector(".sidebar");
  
  if (sidebarToggle && sidebar) {
    sidebarToggle.addEventListener("click", () => {
      sidebar.classList.toggle("collapsed");
    });
  }
}

/* Tab Switching Functionality */
function setupTabSwitching() {
  const tabs = document.querySelectorAll(".tab");
  const panes = document.querySelectorAll(".tab-pane");
  
  tabs.forEach(tab => {
    tab.addEventListener("click", () => {
      const tabName = tab.getAttribute("data-tab");
      
      // Update active tab
      tabs.forEach(t => t.classList.remove("active"));
      tab.classList.add("active");
      
      // Show corresponding pane
      panes.forEach(pane => {
        pane.classList.remove("active");
        if (pane.getAttribute("data-tab") === tabName) {
          pane.classList.add("active");
        }
      });
      updateStepControlVisibility(tabName);
    });
  });
  const activeTab = document.querySelector(".tab.active");
  if (activeTab) {
    updateStepControlVisibility(activeTab.getAttribute("data-tab"));
  }
}

/* Hierarchy Navigation Functions */
function updateHierarchyControls() {
  const scopeButtons = document.querySelectorAll(".hierarchy-scope-toggle button[data-scope]");
  scopeButtons.forEach((button) => {
    const scope = button.dataset.scope || "descendants";
    const active = scope === state.hierarchyScope;
    button.classList.toggle("active", active);
    button.setAttribute("aria-pressed", active ? "true" : "false");
  });
  const searchInput = $("hierarchy-search");
  if (searchInput) {
    searchInput.value = state.nodeSearchQuery || "";
  }
  const blacklistInput = $("module-blacklist");
  if (blacklistInput) {
    blacklistInput.value = state.moduleBlacklistQuery || "";
  }
  normalizeHierarchyRankSelection();
  renderHierarchyRankOptions();
}

function normalizeHierarchyRankSelection() {
  if (state.selectedStep == null) {
    state.hierarchySelectedRanks = [];
    return;
  }
  const available = state.ranks[state.selectedStep] || [];
  if (!available.length) {
    state.hierarchySelectedRanks = [];
    return;
  }
  const filtered = Array.from(new Set(state.hierarchySelectedRanks || [])).filter((rank) =>
    available.includes(rank)
  );
  filtered.sort((a, b) => a - b);
  state.hierarchySelectedRanks = filtered;
}

function renderHierarchyRankOptions() {
  const container = $("hierarchy-rank-options");
  if (!container) return;

  container.innerHTML = "";

  const ranks = state.selectedStep != null ? state.ranks[state.selectedStep] || [] : [];

  if (!ranks.length) {
    const message = document.createElement("div");
    message.className = "hierarchy-empty";
    message.textContent =
      state.selectedStep == null
        ? "Select a step to view ranks."
        : "No ranks available for the selected step.";
    container.appendChild(message);
    return;
  }

  const selected = new Set(state.hierarchySelectedRanks || []);

  ranks.forEach((rank) => {
    const option = document.createElement("label");
    option.className = "rank-option";

    const input = document.createElement("input");
    input.type = "checkbox";
    input.value = String(rank);
    input.checked = selected.has(rank);
    input.disabled = false;
    input.addEventListener("change", async (event) => {
      const value = Number.parseInt(event.target.value, 10);
      let next = Array.from(state.hierarchySelectedRanks || []);
      if (event.target.checked) {
        if (!next.includes(value)) {
          next.push(value);
        }
      } else {
        next = next.filter((item) => item !== value);
      }
      next = Array.from(new Set(next)).sort((a, b) => a - b);
      state.hierarchySelectedRanks = next;
      renderHierarchyRankOptions();
      if (state.hierarchyEnabled) {
        await navigateToHierarchyRoot();
      }
    });
    option.appendChild(input);

    const label = document.createElement("span");
    label.textContent = `Rank ${rank}`;
    option.appendChild(label);

    container.appendChild(option);
  });

  const hint = document.createElement("div");
  hint.className = "hierarchy-rank-hint";
  hint.textContent =
    state.hierarchySelectedRanks.length > 0
      ? "Hierarchy is filtered by selected ranks."
      : "No rank filter applied (showing all ranks).";
  container.appendChild(hint);
}

function nodeSearchQuery() {
  return (state.nodeSearchQuery || "").trim();
}

function moduleBlacklistQuery() {
  return (state.moduleBlacklistQuery || "").trim();
}

function moduleBlacklistTokens() {
  const query = moduleBlacklistQuery();
  if (!query) {
    return [];
  }
  return query
    .split(/\s+/)
    .map((token) => token.trim().toLowerCase())
    .filter(Boolean);
}

function legendFilterQuery() {
  return (state.legendFilterQuery || "").trim();
}

function legendFilterTokens() {
  const query = legendFilterQuery();
  if (!query) {
    return [];
  }
  return query
    .split(/\s+/)
    .map((token) => token.trim().toLowerCase())
    .filter(Boolean);
}

function isLegendMatch(label, tokens) {
  if (!tokens || !tokens.length) {
    return true;
  }
  const lowered = label ? String(label).toLowerCase() : "";
  if (!lowered) {
    return false;
  }
  return tokens.some((token) => lowered.includes(token));
}

function isModuleBlacklisted(name, tokens) {
  const safeName = name ? String(name).toLowerCase() : "";
  if (!safeName || !tokens || !tokens.length) {
    return false;
  }
  return tokens.some((token) => safeName.includes(token));
}

function filterRowsByModuleBlacklist(rows, tokens) {
  const list = Array.isArray(rows) ? rows : [];
  if (!tokens || !tokens.length) {
    return list.slice();
  }
  return list.filter((row) => row && row.module && !isModuleBlacklisted(row.module, tokens));
}

function applyModuleBlacklistToHeatmap() {
  const rawRows = Array.isArray(state.heatmapRowsRaw) ? state.heatmapRowsRaw : [];
  const blacklistTokens = moduleBlacklistTokens();
  let filtered = filterRowsByModuleBlacklist(rawRows, blacklistTokens);
  filtered = applyModuleOrder(filtered);
  state.heatmapRows = filtered;
  if (state.heatmapMeta) {
    state.heatmapMeta = { ...state.heatmapMeta, returned_rows: filtered.length };
  }
  if (!rawRows.length) {
    renderHeatmap(null);
    return;
  }
  renderHeatmap({
    rows: filtered,
    ranks: state.heatmapRanks || [],
    meta: state.heatmapMeta || null,
  });
}

function trendSeriesForCurrentView(allSeries) {
  const series = Array.isArray(allSeries) ? allSeries : [];
  if (!series.length) return [];

  const query = nodeSearchQuery();
  let tokens = null;
  if (query.length) {
    tokens = query
      .split(/\s+/)
      .map((token) => token.trim().toLowerCase())
      .filter(Boolean);
  }
  const blacklistTokens = moduleBlacklistTokens();

  const hierarchyPath =
    state.hierarchyEnabled && typeof state.hierarchyCurrentPath === "string"
      ? state.hierarchyCurrentPath
      : null;
  const rankFilter =
    state.hierarchyEnabled && Array.isArray(state.hierarchySelectedRanks) && state.hierarchySelectedRanks.length
      ? new Set(state.hierarchySelectedRanks.map((r) => Number(r)))
      : null;

  return series.filter((item) => {
    if (!item || !item.module) return false;
    const name = String(item.module);
    const lowered = name.toLowerCase();
    const isActiveRoot = !item.rootId || item.rootId === state.activeSessionId;

    if (blacklistTokens.length && isModuleBlacklisted(lowered, blacklistTokens)) {
      return false;
    }

    // 对非当前 root 的数据不做本地层级/Rank 过滤，保持它们各自的服务器端过滤结果。
    if (!isActiveRoot) {
      return true;
    }

    if (tokens && tokens.length) {
      for (const token of tokens) {
        if (!lowered.includes(token)) {
          return false;
        }
      }
    }

    if (isActiveRoot && hierarchyPath) {
      const prefix = String(hierarchyPath);
      if (name !== prefix && !name.startsWith(prefix + ".") && !name.startsWith(prefix + "/")) {
        return false;
      }
    }

    if (isActiveRoot && rankFilter && Number.isFinite(item.rank) && !rankFilter.has(Number(item.rank))) {
      return false;
    }

    return true;
  });
}

async function refreshNodeFilteredData() {
  if (!state.hasData) {
    state.nodeSearchLoading = false;
    renderHierarchyNodes();
    return;
  }
  state.nodeSearchLoading = true;
  renderHierarchyNodes();
  try {
    rerenderTrendFromCache();
    markHeatmapNeedsRefresh();
  } finally {
    state.nodeSearchLoading = false;
    renderHierarchyNodes();
  }
}

function scheduleNodeFilterRefresh(immediate = false) {
  if (nodeSearchRefreshTimer !== null && typeof window !== "undefined") {
    window.clearTimeout(nodeSearchRefreshTimer);
    nodeSearchRefreshTimer = null;
  }
  if (!state.hasData) {
    return;
  }
  if (immediate || typeof window === "undefined") {
    void refreshNodeFilteredData();
    return;
  }
  nodeSearchRefreshTimer = window.setTimeout(() => {
    nodeSearchRefreshTimer = null;
    void refreshNodeFilteredData();
  }, NODE_SEARCH_DEBOUNCE_MS);
}

function refreshModuleBlacklistData() {
  applyModuleBlacklistToHeatmap();
  if (state.trendSeries && state.trendSeries.length) {
    rerenderTrendFromCache();
  } else {
    renderHierarchyNodes();
  }
}

function scheduleModuleBlacklistRefresh(immediate = false) {
  if (moduleBlacklistRefreshTimer !== null && typeof window !== "undefined") {
    window.clearTimeout(moduleBlacklistRefreshTimer);
    moduleBlacklistRefreshTimer = null;
  }
  if (immediate || typeof window === "undefined") {
    refreshModuleBlacklistData();
    return;
  }
  moduleBlacklistRefreshTimer = window.setTimeout(() => {
    moduleBlacklistRefreshTimer = null;
    refreshModuleBlacklistData();
  }, NODE_SEARCH_DEBOUNCE_MS);
}

function refreshLegendFilter() {
  if (!state.trendChart) {
    if (!legendFilterTokens().length) {
      state.legendFilterSnapshot = null;
    }
    return;
  }
  applyLegendFilter(state.trendChart);
  applyTrendHighlight(state.trendChart);
  renderTrendLegend(state.trendChart);
}

function scheduleLegendFilterRefresh(immediate = false) {
  if (legendFilterRefreshTimer !== null && typeof window !== "undefined") {
    window.clearTimeout(legendFilterRefreshTimer);
    legendFilterRefreshTimer = null;
  }
  if (immediate || typeof window === "undefined") {
    refreshLegendFilter();
    return;
  }
  legendFilterRefreshTimer = window.setTimeout(() => {
    legendFilterRefreshTimer = null;
    refreshLegendFilter();
  }, NODE_SEARCH_DEBOUNCE_MS);
}

function renderHierarchyNodes() {
  const list = $("hierarchy-node-list");
  if (!list) return;

  list.innerHTML = "";

  const query = nodeSearchQuery();
  if (query.length) {
    if (state.nodeSearchLoading) {
      const pending = document.createElement("div");
      pending.className = "hierarchy-empty";
      pending.textContent = "Updating search results...";
      list.appendChild(pending);
      return;
    }
    if (!state.trendModules.length) {
      const empty = document.createElement("div");
      empty.className = "hierarchy-empty";
      empty.textContent = "No modules match the current filters.";
      list.appendChild(empty);
      return;
    }
    const tokens = query
      .split(/\s+/)
      .map((token) => token.trim().toLowerCase())
      .filter(Boolean);
    const blacklistTokens = moduleBlacklistTokens();
    const filteredByQuery = tokens.length
      ? state.trendModules.filter((entry) => {
          const lowered = entry.module.toLowerCase();
          return tokens.every((token) => lowered.includes(token));
        })
      : state.trendModules.slice();
    const filtered = blacklistTokens.length
      ? filteredByQuery.filter((entry) => !isModuleBlacklisted(entry.module, blacklistTokens))
      : filteredByQuery;
    if (!filtered.length) {
      const empty = document.createElement("div");
      empty.className = "hierarchy-empty";
      empty.textContent = "No trend modules match the search keywords.";
      list.appendChild(empty);
      return;
    }
    const summary = document.createElement("div");
    summary.className = "hierarchy-search-summary";
    summary.textContent = `${filtered.length} module${filtered.length === 1 ? "" : "s"} in trend sample`;
    list.appendChild(summary);
    filtered.forEach((entry) => {
      const item = document.createElement("div");
      item.className = "hierarchy-node";
      item.classList.add("module-result");
      item.dataset.module = entry.module;

      const content = document.createElement("div");
      content.className = "hierarchy-node-content";
      const title = document.createElement("div");
      title.className = "hierarchy-node-title";
      title.textContent = entry.module;
      content.appendChild(title);
      if (entry.path) {
        const pathLine = document.createElement("div");
        pathLine.className = "hierarchy-node-path";
        pathLine.textContent = entry.path;
        content.appendChild(pathLine);
      }
      item.appendChild(content);

      const meta = document.createElement("div");
      meta.className = "hierarchy-node-meta";
      meta.textContent = entry.rankLabel;
      item.appendChild(meta);

      list.appendChild(item);
    });
    return;
  }

  if (!state.hierarchyEnabled) {
    const info = document.createElement("div");
    info.className = "hierarchy-empty";
    info.textContent = "Enable hierarchy to browse module groups.";
    list.appendChild(info);
    return;
  }

  if (state.selectedStep == null) {
    const info = document.createElement("div");
    info.className = "hierarchy-empty";
    info.textContent = "Select a step to explore hierarchy nodes.";
    list.appendChild(info);
    return;
  }

  if (!state.hierarchyNodes.length) {
    const empty = document.createElement("div");
    empty.className = "hierarchy-empty";
    empty.textContent = "No child nodes at this level.";
    list.appendChild(empty);
    return;
  }

  state.hierarchyNodes.forEach((node) => {
    const item = document.createElement("button");
    item.type = "button";
    item.className = "hierarchy-node";
    if (node.has_children) {
      item.classList.add("has-children");
    }
    if (node.is_leaf) {
      item.classList.add("is-leaf");
    }
    item.onclick = () => navigateToHierarchyNode(node.path);

    const content = document.createElement("div");
    content.className = "hierarchy-node-content";
    const title = document.createElement("div");
    title.className = "hierarchy-node-title";
    title.textContent = node.name || "(unnamed)";
    content.appendChild(title);
    item.appendChild(content);

    const meta = document.createElement("div");
    meta.className = "hierarchy-node-meta";
    meta.textContent = `${node.leaf_count} module${node.leaf_count === 1 ? "" : "s"}`;
    item.appendChild(meta);

    if (node.has_children) {
      const chevron = document.createElement("span");
      chevron.className = "hierarchy-node-chevron";
      chevron.textContent = ">";
      item.appendChild(chevron);
    }

    list.appendChild(item);
  });
}

function setHierarchyScope(nextScope) {
  const normalized = nextScope === "children" ? "children" : "descendants";
  if (state.hierarchyScope === normalized) {
    return;
  }
  state.hierarchyScope = normalized;
  updateHierarchyControls();
  if (state.hierarchyEnabled) {
    markTrendNeedsRefresh();
    markHeatmapNeedsRefresh();
  }
}

async function toggleHierarchy() {
  state.hierarchyEnabled = !state.hierarchyEnabled;

  const toggleBtn = $("hierarchy-toggle");
  const breadcrumb = $("hierarchy-breadcrumb");
  const panel = $("hierarchy-panel");
  const searchInput = $("hierarchy-search");

  if (toggleBtn) {
    toggleBtn.textContent = state.hierarchyEnabled ? "Disable Hierarchy" : "Enable Hierarchy";
    toggleBtn.classList.toggle("active", state.hierarchyEnabled);
  }

  document.body.classList.toggle("hierarchy-active", state.hierarchyEnabled);

  if (breadcrumb) {
    breadcrumb.hidden = !state.hierarchyEnabled;
  }
  if (panel) {
    panel.hidden = !state.hierarchyEnabled;
  }
  if (searchInput) {
    if (!state.hierarchyEnabled) {
      searchInput.value = "";
    }
  }

  updateHierarchyControls();

  if (!state.hierarchyEnabled) {
    state.hierarchyCurrentPath = null;
    state.hierarchyBreadcrumb = [];
    state.hierarchyNodes = [];
    renderHierarchyNodes();
    updateHierarchyBreadcrumb();
    rerenderTrendFromCache();
    markHeatmapNeedsRefresh();
    return;
  }

  await navigateToHierarchyRoot();
}

async function navigateToHierarchyRoot() {
  if (!state.hierarchyEnabled) return;
  if (state.selectedStep == null) {
    state.hierarchyNodes = [];
    renderHierarchyNodes();
    return;
  }
  try {
    const params = new URLSearchParams({
      step: String(state.selectedStep),
    });
    if (state.selectedSlug) {
      params.set("slug", state.selectedSlug);
    }
    if (state.hierarchySelectedRanks.length) {
      state.hierarchySelectedRanks.forEach((rank) => {
        params.append("ranks", String(rank));
      });
    }
    const response = await jget(`/api/hierarchy/children?${params.toString()}`);
    state.hierarchyNodes = response.children || [];
    state.hierarchyCurrentPath = null;
    state.hierarchyBreadcrumb = [{ name: "Root", path: null }];
    updateHierarchyBreadcrumb();
    renderHierarchyNodes();
    rerenderTrendFromCache();
    markHeatmapNeedsRefresh();
  } catch (error) {
    console.error("Failed to load hierarchy root:", error);
    alert("Failed to load hierarchy: " + error.message);
  }
}

async function navigateToHierarchyNode(nodePath) {
  if (!state.hierarchyEnabled) return;
  if (state.selectedStep == null) return;
  try {
    const params = new URLSearchParams({
      step: String(state.selectedStep),
      parent_path: nodePath,
    });
    if (state.selectedSlug) {
      params.set("slug", state.selectedSlug);
    }
    if (state.hierarchySelectedRanks.length) {
      state.hierarchySelectedRanks.forEach((rank) => {
        params.append("ranks", String(rank));
      });
    }
    const response = await jget(`/api/hierarchy/children?${params.toString()}`);
    state.hierarchyNodes = response.children || [];
    state.hierarchyCurrentPath = nodePath;
    
    // Update breadcrumb
    const pathParts = nodePath.split('.');
    const breadcrumbItems = [{ name: "Root", path: null }];
    
    let currentPath = "";
    for (let i = 0; i < pathParts.length; i++) {
      currentPath = currentPath ? currentPath + '.' + pathParts[i] : pathParts[i];
      breadcrumbItems.push({ 
        name: pathParts[i], 
        path: currentPath 
      });
    }
    
    state.hierarchyBreadcrumb = breadcrumbItems;
    updateHierarchyBreadcrumb();
    renderHierarchyNodes();
    rerenderTrendFromCache();
    markHeatmapNeedsRefresh();
  } catch (error) {
    console.error("Failed to navigate to hierarchy node:", error);
    alert("Failed to navigate: " + error.message);
  }
}

function updateHierarchyBreadcrumb() {
  const breadcrumb = $("hierarchy-breadcrumb");
  if (!breadcrumb) return;
  
  breadcrumb.innerHTML = '';
  
  // Home button
  const homeBtn = document.createElement("button");
  homeBtn.className = "breadcrumb-home";
  homeBtn.innerHTML = "🏠";
  homeBtn.title = "Back to root";
  homeBtn.onclick = () => navigateToHierarchyRoot();
  breadcrumb.appendChild(homeBtn);
  
  const itemsContainer = document.createElement("div");
  itemsContainer.className = "breadcrumb-items";
  
  state.hierarchyBreadcrumb.forEach((item, index) => {
    if (index > 0) {
      const separator = document.createElement("span");
      separator.className = "breadcrumb-separator";
      separator.textContent = "/";
      itemsContainer.appendChild(separator);
    }
    
    const itemDiv = document.createElement("div");
    itemDiv.className = "breadcrumb-item";
    
    if (index < state.hierarchyBreadcrumb.length - 1) {
      const link = document.createElement("button");
      link.className = "breadcrumb-link";
      link.textContent = item.name;
      link.onclick = () => {
        if (item.path) {
          navigateToHierarchyNode(item.path);
        } else {
          navigateToHierarchyRoot();
        }
      };
      itemDiv.appendChild(link);
    } else {
      const current = document.createElement("span");
      current.className = "breadcrumb-current";
      current.textContent = item.name;
      itemDiv.appendChild(current);
    }
    
    itemsContainer.appendChild(itemDiv);
  });
  
  breadcrumb.appendChild(itemsContainer);
}

function attachHierarchyEvents() {
  const toggleBtn = $("hierarchy-toggle");
  if (toggleBtn) {
    toggleBtn.addEventListener("click", toggleHierarchy);
  }

  const scopeButtons = document.querySelectorAll(".hierarchy-scope-toggle button[data-scope]");
  scopeButtons.forEach((button) => {
    button.addEventListener("click", () => {
      const scope = button.dataset.scope || "descendants";
      setHierarchyScope(scope);
    });
  });

  const resetBtn = $("hierarchy-reset");
  const searchInput = $("hierarchy-search");
  const blacklistInput = $("module-blacklist");
  if (searchInput) {
    searchInput.addEventListener("input", (event) => {
      state.nodeSearchQuery = event.target.value || "";
      renderHierarchyNodes();
      scheduleNodeFilterRefresh(false);
    });
  }
  if (blacklistInput) {
    blacklistInput.addEventListener("input", (event) => {
      state.moduleBlacklistQuery = event.target.value || "";
      scheduleModuleBlacklistRefresh(false);
    });
  }
  if (resetBtn) {
    resetBtn.addEventListener("click", (event) => {
      event.preventDefault();
      state.nodeSearchQuery = "";
      if (searchInput) {
        searchInput.value = "";
      }
      renderHierarchyNodes();
      if (state.hierarchyEnabled) {
        navigateToHierarchyRoot();
      } else {
        scheduleNodeFilterRefresh(true);
      }
    });
  }

  updateHierarchyControls();
  renderHierarchyNodes();
}

async function boot() {
  await loadConfig();
  await loadRootCache();
  attachEvents();
  syncSamplingToggle();
  attachHierarchyEvents();
  setupSidebarToggle();
  setupRootTabBar();
  setupTabSwitching();
  resetDashboardState();
}

if (typeof window !== "undefined") {
  boot().catch((err) => {
    console.error(err);
    alert(err.message);
  });
}
