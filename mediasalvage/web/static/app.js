(() => {
  "use strict";

  const state = {
    formats: [],
    selectedFormats: new Set(),
    devices: [],
    workspaceImages: [],
    currentJobId: null,
    currentScanSource: null,
    currentImageJobId: null,
    files: [],
    selectedIds: new Set(),
    mediaFilter: "all",
    viewMode: "grid",
    sseScan: null,
    sseImage: null,
    lastCreatedImagePath: null,
    activeFile: null,
  };

  const $ = (id) => document.getElementById(id);

  function fmtBytes(n) {
    if (!n || n <= 0) return "0 B";
    const units = ["B", "KB", "MB", "GB", "TB"];
    let v = n;
    let i = 0;
    while (v >= 1024 && i < units.length - 1) {
      v /= 1024;
      i++;
    }
    return `${v < 10 && i > 0 ? v.toFixed(1) : Math.round(v)} ${units[i]}`;
  }

  function fmtDuration(sec) {
    if (sec === null || sec === undefined || Number.isNaN(sec)) return "—";
    const total = Math.max(0, Math.round(sec));
    const m = Math.floor(total / 60);
    const s = total % 60;
    return `${m}:${String(s).padStart(2, "0")}`;
  }

  function esc(str) {
    return String(str ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  let toastTimer = null;
  function showToast(msg) {
    const el = $("toast");
    el.textContent = msg;
    el.classList.remove("hidden");
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => el.classList.add("hidden"), 3200);
  }

  async function apiJson(url, opts = {}) {
    const res = await fetch(url, opts);
    if (!res.ok) {
      let detail = `HTTP ${res.status}`;
      try {
        const body = await res.json();
        detail = body.detail || detail;
      } catch (_) {}
      throw new Error(detail);
    }
    return res.json();
  }

  // ---------------- View switching ----------------
  function switchView(viewName) {
    document.querySelectorAll(".nav-tab").forEach((btn) => {
      btn.classList.toggle("active", btn.dataset.view === viewName);
    });
    document.querySelectorAll(".view-panel").forEach((panel) => {
      panel.classList.toggle("active", panel.id === `view-${viewName}`);
    });
    if (viewName === "history") loadJobs();
    if (viewName === "imaging") loadDevices();
  }

  // ---------------- Init & Formats ----------------
  async function init() {
    bindEvents();
    try {
      const info = await apiJson("/api/info");
      state.formats = info.formats || [];
      const pyav = $("pyav-indicator");
      if (info.pyav_available) {
        pyav.textContent = "PyAV Verifier Ready";
        pyav.classList.add("ok");
      } else {
        pyav.textContent = "PyAV Missing";
      }
      renderFormatChips();
      populateFormatFilter();
    } catch (err) {
      showToast(`Failed to connect: ${err.message}`);
    }
    await loadDevices();
    await loadMostRecentJob();
  }

  function renderFormatChips() {
    const vBox = $("video-formats");
    const aBox = $("audio-formats");
    vBox.innerHTML = "";
    aBox.innerHTML = "";
    state.selectedFormats.clear();

    for (const fmt of state.formats) {
      state.selectedFormats.add(fmt.extension);
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "chip-toggle selected";
      btn.textContent = fmt.extension;
      btn.title = fmt.description;
      btn.dataset.ext = fmt.extension;
      btn.dataset.type = fmt.media_type;
      btn.addEventListener("click", () => {
        if (state.selectedFormats.has(fmt.extension)) {
          state.selectedFormats.delete(fmt.extension);
          btn.classList.remove("selected");
        } else {
          state.selectedFormats.add(fmt.extension);
          btn.classList.add("selected");
        }
      });
      (fmt.media_type === "video" ? vBox : aBox).appendChild(btn);
    }
  }

  function setFormatPreset(mode) {
    state.selectedFormats.clear();
    document.querySelectorAll(".chip-toggle").forEach((btn) => {
      const on = mode === "all" || btn.dataset.type === mode;
      btn.classList.toggle("selected", on);
      if (on) state.selectedFormats.add(btn.dataset.ext);
    });
  }

  function populateFormatFilter() {
    const sel = $("filter-extension");
    sel.innerHTML = `<option value="all">All formats</option>`;
    for (const fmt of state.formats) {
      const opt = document.createElement("option");
      opt.value = fmt.extension;
      opt.textContent = `${fmt.extension.toUpperCase()} (${fmt.media_type})`;
      sel.appendChild(opt);
    }
  }

  // ---------------- Devices & Workspace Images ----------------
  async function loadDevices() {
    try {
      const data = await apiJson("/api/devices");
      state.devices = data.devices || [];
      state.workspaceImages = data.workspace_images || [];
      renderDeviceDropdown();
      renderDevicesTable();
    } catch (err) {
      showToast(`Device scan error: ${err.message}`);
    }
  }

  function renderDeviceDropdown() {
    const sel = $("source-preset-select");
    sel.innerHTML = `<option value="">Choose detected device or image…</option>`;
    if (state.workspaceImages.length) {
      const g = document.createElement("optgroup");
      g.label = "Workspace Disk Images";
      for (const img of state.workspaceImages) {
        const o = document.createElement("option");
        o.value = img.path;
        o.textContent = `${img.name} (${fmtBytes(img.size_bytes)})`;
        g.appendChild(o);
      }
      sel.appendChild(g);
    }
    if (state.devices.length) {
      const g = document.createElement("optgroup");
      g.label = "Physical Drives & Removable Cards";
      for (const d of state.devices) {
        const o = document.createElement("option");
        o.value = d.path;
        const rmTag = d.removable ? " [Removable]" : "";
        o.textContent = `${d.path} — ${fmtBytes(d.size_bytes)}${rmTag} ${d.model || ""}`.trim();
        g.appendChild(o);
      }
      sel.appendChild(g);
    }
  }

  function renderDevicesTable() {
    const box = $("devices-table-container");
    if (!state.devices.length) {
      box.innerHTML = `<p class="muted" style="margin:0;">No block devices detected. You can still type a raw device path or image file path above.</p>`;
      return;
    }
    const rows = state.devices
      .map(
        (d) => `
        <tr>
          <td class="mono strong">${esc(d.path)}</td>
          <td>${esc(d.device_type)}${d.removable ? " · Removable" : ""}</td>
          <td class="mono">${fmtBytes(d.size_bytes)}</td>
          <td>${esc(d.fstype || "—")}</td>
          <td>${esc([d.model, d.label, d.mountpoint].filter(Boolean).join(" · ") || "—")}</td>
          <td><button class="link-btn" data-use-src="${esc(d.path)}" type="button">Use</button></td>
        </tr>`
      )
      .join("");
    box.innerHTML = `
      <table class="data-table">
        <thead><tr><th>Path</th><th>Type</th><th>Size</th><th>FS</th><th>Details</th><th></th></tr></thead>
        <tbody>${rows}</tbody>
      </table>`;
    box.querySelectorAll("[data-use-src]").forEach((btn) => {
      btn.addEventListener("click", () => {
        $("img-source").value = btn.dataset.useSrc;
      });
    });
  }

  // ---------------- Demo & Upload ----------------
  async function generateDemoAndOptionallyScan(autoScan = false) {
    const btn = $("btn-generate-demo");
    btn.disabled = true;
    try {
      showToast("Generating simulated corrupted SD card image…");
      const info = await apiJson("/api/demo", { method: "POST" });
      await loadDevices();
      $("source-path-input").value = info.image_path;
      showToast(`Created sample image (${fmtBytes(info.size_bytes)}, ${info.embedded_count} embedded media files).`);
      if (autoScan) {
        switchView("recover");
        await startScan();
      }
    } catch (err) {
      showToast(`Sample generation failed: ${err.message}`);
    } finally {
      btn.disabled = false;
    }
  }

  async function uploadImageFile(file) {
    if (!file) return;
    const label = $("upload-label");
    label.textContent = `Uploading ${file.name}…`;
    try {
      const fd = new FormData();
      fd.append("file", file);
      const res = await fetch("/api/upload", { method: "POST", body: fd });
      if (!res.ok) throw new Error(`Upload failed (HTTP ${res.status})`);
      const data = await res.json();
      $("source-path-input").value = data.path;
      await loadDevices();
      showToast(`Uploaded ${data.name} (${fmtBytes(data.size_bytes)})`);
    } catch (err) {
      showToast(err.message);
    } finally {
      label.textContent = "Upload disk image (.img, .dd, .raw)";
    }
  }

  // ---------------- Scan Execution & SSE ----------------
  async function startScan() {
    const sourcePath = $("source-path-input").value.trim();
    if (!sourcePath) {
      showToast("Choose a disk image or device path first (or click Sample SD Card).");
      return;
    }
    if (!state.selectedFormats.size) {
      showToast("Select at least one video or audio format.");
      return;
    }

    const payload = {
      source_path: sourcePath,
      formats: Array.from(state.selectedFormats),
      verify_media: $("opt-verify").checked,
      deduplicate: $("opt-dedup").checked,
      sector_aligned_only: $("opt-sector-aligned").checked,
      min_file_size_bytes: Math.max(512, (parseInt($("opt-min-kb").value, 10) || 4) * 1024),
      max_file_size_mb: Math.max(1, parseInt($("opt-max-mb").value, 10) || 4096),
    };

    try {
      const job = await apiJson("/api/jobs/scan", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      state.currentJobId = job.id;
      state.files = [];
      state.selectedIds.clear();
      updateScanProgressUI(job);
      renderFiles();
      setScanningState(true);
      subscribeScanEvents(job.id);
    } catch (err) {
      showToast(`Cannot start scan: ${err.message}`);
    }
  }

  function subscribeScanEvents(jobId) {
    if (state.sseScan) state.sseScan.close();
    const es = new EventSource(`/api/jobs/${jobId}/events`);
    state.sseScan = es;

    es.addEventListener("progress", (ev) => {
      const job = JSON.parse(ev.data);
      updateScanProgressUI(job);
    });
    es.addEventListener("file", (ev) => {
      const rf = JSON.parse(ev.data);
      if (!state.files.some((f) => f.id === rf.id)) {
        state.files.push(rf);
        renderFiles();
      }
    });
    es.addEventListener("done", async (ev) => {
      const job = JSON.parse(ev.data);
      updateScanProgressUI(job);
      setScanningState(false);
      es.close();
      state.sseScan = null;
      await refreshFilesForJob(job.id);
      if (job.status === "completed") {
        showToast(`Recovery complete: ${job.recovered_count} media file(s) found.`);
      } else if (job.status === "failed") {
        showToast(`Scan failed: ${job.error_message}`);
      } else if (job.status === "cancelled") {
        showToast("Scan stopped.");
      }
    });
    es.onerror = () => {
      // EventSource automatically retries; ignore transient closes after completion
    };
  }

  function setScanningState(running) {
    $("btn-start-scan").classList.toggle("hidden", running);
    $("btn-stop-scan").classList.toggle("hidden", !running);
  }

  function updateScanProgressUI(job) {
    const card = $("scan-progress-card");
    card.classList.remove("hidden");
    const pct = job.progress_pct ?? 0;
    const fill = $("progress-fill");
    fill.style.width = `${pct}%`;
    fill.classList.toggle("done", job.status === "completed");
    fill.classList.toggle("error", job.status === "failed");

    const labelMap = {
      running: "Scanning storage sectors…",
      completed: "Recovery scan completed",
      cancelled: "Scan cancelled",
      failed: `Scan failed: ${job.error_message || ""}`,
      pending: "Queued…",
    };
    $("progress-status-label").textContent = labelMap[job.status] || job.status;
    $("progress-pct").textContent = `${pct.toFixed(1)}%`;
    $("progress-speed").textContent = `${(job.speed_mb_s || 0).toFixed(1)} MB/s`;
    $("progress-offset").textContent = `0x${(job.current_offset || 0).toString(16).toUpperCase().padStart(10, "0")}`;

    $("stat-total").textContent = job.recovered_count || 0;
    $("stat-healthy").textContent = job.healthy_count || 0;
    $("stat-partial").textContent = job.partial_count || 0;
    $("stat-corrupted").textContent = job.corrupted_count || 0;
    $("stat-dups").textContent = job.duplicate_count || 0;

    const links = $("manifest-links");
    if (job.status === "completed" || job.status === "cancelled") {
      links.classList.remove("hidden");
      $("link-manifest-csv").href = `/api/jobs/${job.id}/manifest/csv`;
      $("link-manifest-json").href = `/api/jobs/${job.id}/manifest/json`;
    } else {
      links.classList.add("hidden");
    }
  }

  // ---------------- Loading & Filtering Files ----------------
  async function loadMostRecentJob() {
    try {
      const data = await apiJson("/api/jobs");
      const lastScan = (data.jobs || []).find((j) => j.kind === "scan");
      if (lastScan) {
        state.currentJobId = lastScan.id;
        updateScanProgressUI(lastScan);
        if (lastScan.status === "running") {
          setScanningState(true);
          subscribeScanEvents(lastScan.id);
        }
        await refreshFilesForJob(lastScan.id);
      }
    } catch (_) {}
  }

  async function refreshFilesForJob(jobId) {
    if (!jobId) return;
    const params = new URLSearchParams({ job_id: jobId });
    const data = await apiJson(`/api/files?${params.toString()}`);
    state.files = data.files || [];
    renderFiles();
  }

  function getFilteredFiles() {
    const health = $("filter-health").value;
    const ext = $("filter-extension").value;
    const hideDups = $("filter-hide-dups").checked;
    const q = $("filter-search").value.trim().toLowerCase();

    return state.files.filter((f) => {
      if (state.mediaFilter !== "all" && f.media_type !== state.mediaFilter) return false;
      if (health !== "all" && f.health !== health) return false;
      if (ext !== "all" && f.extension !== ext) return false;
      if (hideDups && f.is_duplicate) return false;
      if (q) {
        const hay = `${f.filename} ${f.extension} ${f.offset_hex} ${f.sha256} ${f.metadata?.video_codec || ""} ${f.metadata?.audio_codec || ""} ${f.recovery_notes}`.toLowerCase();
        if (!hay.includes(q)) return false;
      }
      return true;
    });
  }

  function renderWaveform(peaks) {
    const bars = peaks && peaks.length ? peaks : Array.from({ length: 36 }, (_, i) => 0.25 + 0.55 * Math.abs(Math.sin(i * 0.45)));
    return `<div class="waveform" aria-hidden="true">${bars
      .map((p) => `<div class="waveform-bar" style="height:${Math.max(8, Math.round(p * 100))}%"></div>`)
      .join("")}</div>`;
  }

  function streamSummary(f) {
    const m = f.metadata || {};
    if (f.media_type === "video") {
      const parts = [];
      if (m.video_codec) parts.push(m.video_codec.toUpperCase());
      if (m.width && m.height) parts.push(`${m.width}×${m.height}`);
      return parts.join(" · ") || "Video stream";
    }
    const parts = [];
    if (m.audio_codec) parts.push(m.audio_codec.toUpperCase());
    if (m.sample_rate) parts.push(`${Math.round(m.sample_rate / 1000)} kHz`);
    return parts.join(" · ") || "Audio stream";
  }

  function renderFiles() {
    const visible = getFilteredFiles();
    const empty = $("empty-state");
    const grid = $("results-grid");
    const tableWrap = $("results-table-wrap");

    if (!visible.length) {
      grid.classList.add("hidden");
      tableWrap.classList.add("hidden");
      empty.classList.remove("hidden");
      if (state.files.length > 0) {
        empty.querySelector("h2").textContent = "No files match your filters";
        empty.querySelector("p").textContent = "Clear the search box or adjust health/format filters to see recovered files.";
      }
      updateBatchBar();
      return;
    }

    empty.classList.add("hidden");
    if (state.viewMode === "grid") {
      tableWrap.classList.add("hidden");
      grid.classList.remove("hidden");
      grid.innerHTML = visible
        .map((f) => {
          const isSel = state.selectedIds.has(f.id);
          const preview =
            f.media_type === "video" && f.thumbnail_path
              ? `<img src="/api/files/${esc(f.id)}/thumbnail" alt="Preview frame for ${esc(f.filename)}" loading="lazy" />`
              : f.media_type === "audio"
              ? renderWaveform(f.waveform_peaks)
              : `<span class="mono" style="color:#94a3b8;">NO PREVIEW</span>`;
          const stageClass = f.media_type === "audio" ? "card-preview audio-stage" : "card-preview";
          return `
            <article class="media-card ${isSel ? "selected" : ""}" data-id="${esc(f.id)}">
              <div class="${stageClass}">
                <input class="card-check" type="checkbox" data-check="${esc(f.id)}" ${isSel ? "checked" : ""} aria-label="Select ${esc(f.filename)}" />
                ${preview}
                <span class="fmt-badge">${esc(f.extension)}</span>
                ${f.metadata?.duration_sec != null ? `<span class="duration-pill">${fmtDuration(f.metadata.duration_sec)}</span>` : ""}
              </div>
              <div class="card-body">
                <div class="card-name" title="${esc(f.filename)}">${esc(f.filename)}</div>
                <div class="card-meta-row">
                  <span><span class="health-badge ${esc(f.health)}">${esc(f.health)}</span>${f.is_duplicate ? `<span class="dup-tag">DUP</span>` : ""}</span>
                  <span class="mono">${fmtBytes(f.size_bytes)}</span>
                </div>
                <div class="card-sub-row">
                  <span>${esc(streamSummary(f))}</span>
                  <span class="mono">${esc(f.offset_hex)}</span>
                </div>
              </div>
            </article>`;
        })
        .join("");

      grid.querySelectorAll(".media-card").forEach((card) => {
        card.addEventListener("click", (ev) => {
          if (ev.target.matches("input[type='checkbox']")) return;
          openInspector(card.dataset.id);
        });
      });
      grid.querySelectorAll("[data-check]").forEach((cb) => {
        cb.addEventListener("change", () => toggleSelect(cb.dataset.check, cb.checked));
      });
    } else {
      grid.classList.add("hidden");
      tableWrap.classList.remove("hidden");
      const tbody = $("results-table-body");
      tbody.innerHTML = visible
        .map((f) => {
          const isSel = state.selectedIds.has(f.id);
          return `
            <tr data-id="${esc(f.id)}">
              <td><input type="checkbox" data-check="${esc(f.id)}" ${isSel ? "checked" : ""} aria-label="Select ${esc(f.filename)}" /></td>
              <td class="mono">${esc(f.filename)}${f.is_duplicate ? `<span class="dup-tag">DUP</span>` : ""}</td>
              <td><span class="fmt-badge">${esc(f.extension)}</span></td>
              <td><span class="health-badge ${esc(f.health)}">${esc(f.health)}</span></td>
              <td class="mono">${fmtDuration(f.metadata?.duration_sec)}</td>
              <td>${esc(streamSummary(f))}</td>
              <td class="mono">${fmtBytes(f.size_bytes)}</td>
              <td class="mono muted">${esc(f.offset_hex)}</td>
              <td><a class="link-btn" href="/api/files/${esc(f.id)}/download" download onclick="event.stopPropagation()">Save</a></td>
            </tr>`;
        })
        .join("");
      tbody.querySelectorAll("tr").forEach((row) => {
        row.addEventListener("click", (ev) => {
          if (ev.target.matches("input[type='checkbox']") || ev.target.matches("a")) return;
          openInspector(row.dataset.id);
        });
      });
      tbody.querySelectorAll("[data-check]").forEach((cb) => {
        cb.addEventListener("change", () => toggleSelect(cb.dataset.check, cb.checked));
      });
    }

    updateBatchBar();
  }

  function toggleSelect(id, checked) {
    if (checked) state.selectedIds.add(id);
    else state.selectedIds.delete(id);
    updateBatchBar();
    document.querySelectorAll(`[data-id="${CSS.escape(id)}"]`).forEach((el) => {
      if (el.classList.contains("media-card")) el.classList.toggle("selected", checked);
    });
  }

  function updateBatchBar() {
    const bar = $("batch-bar");
    const count = state.selectedIds.size;
    $("selected-count").textContent = count;
    bar.classList.toggle("hidden", count === 0);
  }

  async function downloadSelectedZip() {
    if (!state.selectedIds.size) return;
    try {
      const res = await fetch("/api/files/export-zip", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ file_ids: Array.from(state.selectedIds) }),
      });
      if (!res.ok) throw new Error("ZIP export failed");
      const blob = await res.blob();
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = "mediasalvage_recovered.zip";
      document.body.appendChild(a);
      a.click();
      a.remove();
      URL.revokeObjectURL(url);
      showToast(`Exported ${state.selectedIds.size} file(s) to ZIP.`);
    } catch (err) {
      showToast(err.message);
    }
  }

  // ---------------- Inspector Drawer ----------------
  async function openInspector(fileId) {
    const rf = state.files.find((x) => x.id === fileId);
    if (!rf) return;
    state.activeFile = rf;

    $("insp-badge").textContent = rf.extension;
    $("insp-filename").textContent = rf.filename;
    $("insp-health").innerHTML = `<span class="health-badge ${esc(rf.health)}">${esc(rf.health)}</span>`;
    $("insp-confidence").textContent = `${Math.round((rf.confidence || 0) * 100)}%`;
    $("insp-note").textContent = rf.recovery_notes || "—";
    $("insp-offset-hex").textContent = `${rf.offset_hex} (${rf.offset_bytes.toLocaleString()} B)`;
    $("insp-size").textContent = `${fmtBytes(rf.size_bytes)} (${rf.size_bytes.toLocaleString()} B)`;
    $("insp-sha").textContent = rf.sha256;
    $("insp-download-link").href = `/api/files/${encodeURIComponent(rf.id)}/download`;
    $("insp-download-link").setAttribute("download", rf.filename);

    const errWrap = $("insp-err-wrap");
    if (rf.metadata?.error_detail) {
      errWrap.classList.remove("hidden");
      $("insp-err").textContent = rf.metadata.error_detail;
    } else {
      errWrap.classList.add("hidden");
    }

    const m = rf.metadata || {};
    const props = [
      ["Container", m.container || rf.extension.toUpperCase()],
      ["Duration", fmtDuration(m.duration_sec)],
      ["Video codec", m.video_codec ? m.video_codec.toUpperCase() : "—"],
      ["Resolution", m.width && m.height ? `${m.width} × ${m.height}${m.fps ? ` @ ${m.fps} fps` : ""}` : "—"],
      ["Audio codec", m.audio_codec ? m.audio_codec.toUpperCase() : "—"],
      ["Sample rate", m.sample_rate ? `${m.sample_rate} Hz (${m.channels || "?"} ch)` : "—"],
      ["Decoded frames", m.decoded_frames != null ? String(m.decoded_frames) : "—"],
      ["Bitrate", m.bitrate ? `${Math.round(m.bitrate / 1000)} kbps` : "—"],
    ];
    $("insp-media-props").innerHTML = props
      .map(([k, v]) => `<div class="kv-item"><span>${esc(k)}</span><strong class="mono">${esc(v)}</strong></div>`)
      .join("");

    const stage = $("insp-player-stage");
    const streamUrl = `/api/files/${encodeURIComponent(rf.id)}/stream`;
    if (rf.media_type === "video") {
      stage.innerHTML = `<video controls preload="metadata" src="${streamUrl}"></video>`;
    } else {
      stage.innerHTML = `<audio controls preload="metadata" src="${streamUrl}"></audio>`;
    }

    $("drawer-backdrop").classList.remove("hidden");
    $("inspector-drawer").classList.remove("hidden");
    $("insp-hex").textContent = "Loading header bytes…";

    try {
      const hx = await apiJson(`/api/files/${encodeURIComponent(rf.id)}/hex?length=256`);
      $("insp-hex").innerHTML = (hx.rows || [])
        .map(
          (r) =>
            `<span class="hx-off">${esc(r.offset)}</span>  ${esc(r.hex.padEnd(47, " "))}  <span class="hx-asc">${esc(r.ascii)}</span>`
        )
        .join("\n");
    } catch (err) {
      $("insp-hex").textContent = `Could not load hex dump: ${err.message}`;
    }
  }

  function closeInspector() {
    $("drawer-backdrop").classList.add("hidden");
    $("inspector-drawer").classList.add("hidden");
    $("insp-player-stage").innerHTML = "";
    state.activeFile = null;
  }

  // ---------------- Disk Imaging ----------------
  async function startImaging() {
    const src = $("img-source").value.trim();
    if (!src) {
      showToast("Enter or select a source device or file to image.");
      return;
    }
    const payload = {
      source_path: src,
      output_image_path: $("img-dest").value.trim() || null,
      chunk_size_mb: parseInt($("img-chunk-mb").value, 10) || 1,
      sector_size: parseInt($("img-sector-size").value, 10) || 512,
    };
    try {
      const job = await apiJson("/api/jobs/image", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      state.currentImageJobId = job.id;
      state.lastCreatedImagePath = job.output_path;
      $("img-progress-box").classList.remove("hidden");
      $("btn-scan-created-img").classList.add("hidden");
      $("btn-start-image").classList.add("hidden");
      $("btn-stop-image").classList.remove("hidden");
      subscribeImageEvents(job.id);
    } catch (err) {
      showToast(`Imaging failed: ${err.message}`);
    }
  }

  function subscribeImageEvents(jobId) {
    if (state.sseImage) state.sseImage.close();
    const es = new EventSource(`/api/jobs/${jobId}/events`);
    state.sseImage = es;
    const paint = (j) => {
      $("img-pct").textContent = `${(j.progress_pct || 0).toFixed(1)}%`;
      $("img-fill").style.width = `${j.progress_pct || 0}%`;
      $("img-fill").classList.toggle("done", j.status === "completed");
      $("img-fill").classList.toggle("error", j.status === "failed");
      $("img-speed").textContent = `${(j.speed_mb_s || 0).toFixed(1)} MB/s`;
      $("img-bad-sectors").textContent = j.bad_sectors || 0;
      $("img-status-text").textContent =
        j.status === "running"
          ? "Creating read-only backup image…"
          : j.status === "completed"
          ? `Backup complete (${j.output_path})`
          : j.status === "failed"
          ? `Failed: ${j.error_message}`
          : "Cancelled";
    };
    es.addEventListener("progress", (ev) => paint(JSON.parse(ev.data)));
    es.addEventListener("done", (ev) => {
      const j = JSON.parse(ev.data);
      paint(j);
      $("btn-start-image").classList.remove("hidden");
      $("btn-stop-image").classList.add("hidden");
      if (j.status === "completed") {
        $("btn-scan-created-img").classList.remove("hidden");
        loadDevices();
      }
      es.close();
      state.sseImage = null;
    });
  }

  // ---------------- Job History ----------------
  async function loadJobs() {
    try {
      const data = await apiJson("/api/jobs");
      const tbody = $("jobs-table-body");
      const jobs = data.jobs || [];
      if (!jobs.length) {
        tbody.innerHTML = `<tr><td colspan="8" class="muted" style="text-align:center;padding:24px;">No jobs recorded yet.</td></tr>`;
        return;
      }
      tbody.innerHTML = jobs
        .map((j) => {
          const badgeCls = j.status === "completed" ? "healthy" : j.status === "failed" ? "corrupted" : "partial";
          const detail = j.kind === "scan" ? `${j.recovered_count} files` : `${j.bad_sectors} bad sec`;
          const started = j.started_at ? new Date(j.started_at).toLocaleString() : "—";
          return `
            <tr>
              <td class="mono">${esc(j.id)}</td>
              <td>${esc(j.kind)}</td>
              <td class="mono" title="${esc(j.source_path)}">${esc(j.source_path.split("/").pop())}</td>
              <td><span class="health-badge ${badgeCls}">${esc(j.status)}</span></td>
              <td class="mono">${(j.progress_pct || 0).toFixed(0)}%</td>
              <td class="mono">${esc(detail)}</td>
              <td>${esc(started)}</td>
              <td>${j.kind === "scan" ? `<button class="link-btn" data-open-job="${esc(j.id)}" type="button">Open</button>` : ""}</td>
            </tr>`;
        })
        .join("");
      tbody.querySelectorAll("[data-open-job]").forEach((btn) => {
        btn.addEventListener("click", async () => {
          const jid = btn.dataset.openJob;
          const j = await apiJson(`/api/jobs/${jid}`);
          state.currentJobId = jid;
          updateScanProgressUI(j);
          await refreshFilesForJob(jid);
          switchView("recover");
        });
      });
    } catch (err) {
      showToast(`History error: ${err.message}`);
    }
  }

  // ---------------- Event Bindings ----------------
  function bindEvents() {
    document.querySelectorAll(".nav-tab").forEach((btn) => {
      btn.addEventListener("click", () => switchView(btn.dataset.view));
    });
    $("btn-refresh-devices").addEventListener("click", loadDevices);
    $("btn-img-refresh-dev").addEventListener("click", loadDevices);
    $("source-preset-select").addEventListener("change", (ev) => {
      if (ev.target.value) $("source-path-input").value = ev.target.value;
    });

    const dz = $("upload-dropzone");
    const fileInput = $("upload-file-input");
    fileInput.addEventListener("change", () => uploadImageFile(fileInput.files[0]));
    dz.addEventListener("dragover", (e) => { e.preventDefault(); dz.classList.add("dragover"); });
    dz.addEventListener("dragleave", () => dz.classList.remove("dragover"));
    dz.addEventListener("drop", (e) => {
      e.preventDefault();
      dz.classList.remove("dragover");
      if (e.dataTransfer.files[0]) uploadImageFile(e.dataTransfer.files[0]);
    });

    $("btn-fmt-all").addEventListener("click", () => setFormatPreset("all"));
    $("btn-fmt-video").addEventListener("click", () => setFormatPreset("video"));
    $("btn-fmt-audio").addEventListener("click", () => setFormatPreset("audio"));

    $("btn-generate-demo").addEventListener("click", () => generateDemoAndOptionallyScan(false));
    $("btn-empty-demo").addEventListener("click", () => generateDemoAndOptionallyScan(true));
    $("btn-empty-imaging").addEventListener("click", () => switchView("imaging"));

    $("btn-start-scan").addEventListener("click", startScan);
    $("btn-stop-scan").addEventListener("click", () => {
      if (state.currentJobId) fetch(`/api/jobs/${state.currentJobId}/cancel`, { method: "POST" });
    });

    document.querySelectorAll(".seg-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        document.querySelectorAll(".seg-btn").forEach((b) => b.classList.remove("active"));
        btn.classList.add("active");
        state.mediaFilter = btn.dataset.media;
        renderFiles();
      });
    });

    $("filter-health").addEventListener("change", renderFiles);
    $("filter-extension").addEventListener("change", renderFiles);
    $("filter-hide-dups").addEventListener("change", renderFiles);
    $("filter-search").addEventListener("input", renderFiles);

    $("btn-view-grid").addEventListener("click", () => {
      state.viewMode = "grid";
      $("btn-view-grid").classList.add("active");
      $("btn-view-table").classList.remove("active");
      renderFiles();
    });
    $("btn-view-table").addEventListener("click", () => {
      state.viewMode = "table";
      $("btn-view-table").classList.add("active");
      $("btn-view-grid").classList.remove("active");
      renderFiles();
    });

    const toggleAll = (checked) => {
      const visible = getFilteredFiles();
      visible.forEach((f) => (checked ? state.selectedIds.add(f.id) : state.selectedIds.delete(f.id)));
      renderFiles();
    };
    $("select-all-visible").addEventListener("change", (e) => toggleAll(e.target.checked));
    $("table-select-all").addEventListener("change", (e) => toggleAll(e.target.checked));
    $("btn-clear-selection").addEventListener("click", () => {
      state.selectedIds.clear();
      renderFiles();
    });
    $("btn-download-zip").addEventListener("click", downloadSelectedZip);

    $("btn-close-drawer").addEventListener("click", closeInspector);
    $("drawer-backdrop").addEventListener("click", closeInspector);
    document.addEventListener("keydown", (e) => {
      if (e.key === "Escape") closeInspector();
    });
    $("insp-copy-sha").addEventListener("click", async () => {
      if (!state.activeFile) return;
      try {
        await navigator.clipboard.writeText(state.activeFile.sha256);
        showToast("SHA-256 digest copied.");
      } catch (_) {
        showToast("Copy failed — select digest manually.");
      }
    });

    $("btn-start-image").addEventListener("click", startImaging);
    $("btn-stop-image").addEventListener("click", () => {
      if (state.currentImageJobId) fetch(`/api/jobs/${state.currentImageJobId}/cancel`, { method: "POST" });
    });
    $("btn-scan-created-img").addEventListener("click", () => {
      if (state.lastCreatedImagePath) {
        $("source-path-input").value = state.lastCreatedImagePath;
        switchView("recover");
      }
    });
    $("btn-refresh-jobs").addEventListener("click", loadJobs);
  }

  document.addEventListener("DOMContentLoaded", init);
})();
