// Tabs + the Gemini caption generator tab.
(() => {
  const $ = (id) => document.getElementById(id);
  const tabs = { download: $("tab-download"), caption: $("tab-caption") };

  function showTab(name) {
    for (const [key, btn] of Object.entries(tabs)) {
      const on = key === name;
      btn.setAttribute("aria-selected", String(on));
      $("panel-" + key).hidden = !on;
    }
    try { localStorage.setItem("instasave-tab", name); } catch {}
  }
  tabs.download.onclick = () => showTab("download");
  tabs.caption.onclick = () => showTab("caption");
  let saved = null;
  try { saved = localStorage.getItem("instasave-tab"); } catch {}
  showTab(location.hash === "#caption" ? "caption" : saved === "caption" ? "caption" : "download");

  // "Write caption" button on downloader results: reuse the same link
  $("to-caption").onclick = () => {
    $("cap-url").value = $("url").value;
    $("cap-file").value = "";
    showTab("caption");
    $("cap-url").scrollIntoView({ behavior: "smooth", block: "center" });
  };

  // Load models + whether the API key is set
  fetch("/api/caption/models").then((r) => r.json()).then((d) => {
    const sel = $("cap-model");
    d.models.forEach((m) => sel.append(new Option(m, m)));
    if (!d.configured) {
      $("cap-notice").textContent =
        "Gemini API key missing: add GEMINI_API_KEY=your_key to the .env file in the app folder, then restart the app.";
      $("cap-notice").hidden = false;
    }
  }).catch(() => {});

  $("cap-paste").onclick = async () => {
    try { $("cap-url").value = (await navigator.clipboard.readText()).trim(); } catch {}
    $("cap-url").focus();
  };
  // A link and a file are alternatives: picking one clears the other
  $("cap-file").onchange = () => { if ($("cap-file").files.length) $("cap-url").value = ""; };
  $("cap-url").oninput = () => { if ($("cap-url").value) $("cap-file").value = ""; };

  function setError(msg) { $("cap-error").textContent = msg || ""; $("cap-error").hidden = !msg; }

  async function generate() {
    const url = $("cap-url").value.trim();
    const file = $("cap-file").files[0];
    if (!url && !file) return setError("Paste a link or choose a video/photo first.");
    setError("");
    $("cap-go").disabled = $("cap-again").disabled = true;
    $("cap-progress").hidden = false;
    $("cap-stage").textContent = file ? "Uploading your file…" : "Starting…";

    const body = new FormData();
    if (file) body.append("file", file); else body.append("url", url);
    body.append("hint", $("cap-hint").value);
    body.append("model", $("cap-model").value);
    try {
      const res = await fetch("/api/caption", { method: "POST", body });
      let job = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(job.detail || `Request failed (${res.status})`);
      while (job.status === "queued" || job.status === "running") {
        await new Promise((r) => setTimeout(r, 1500));
        const r = await fetch("/api/jobs/" + job.id);
        job = await r.json();
        if (!r.ok) throw new Error(job.detail || "Caption job failed");
        $("cap-stage").textContent = job.stage + "…";
      }
      if (job.status === "error") throw new Error(job.error);
      $("cap-text").value = job.result.caption;
      $("cap-meta").textContent = "Written by " + job.result.model;
      $("cap-copy").textContent = "📋 Copy caption";
      $("cap-result").hidden = false;
      $("cap-result").scrollIntoView({ behavior: "smooth", block: "start" });
    } catch (err) {
      setError(err.message);
    } finally {
      $("cap-progress").hidden = true;
      $("cap-go").disabled = $("cap-again").disabled = false;
    }
  }

  $("cap-form").onsubmit = (e) => { e.preventDefault(); generate(); };
  $("cap-again").onclick = generate;
  $("cap-copy").onclick = async () => {
    const text = $("cap-text").value;
    try { await navigator.clipboard.writeText(text); }
    catch { $("cap-text").select(); document.execCommand("copy"); }  // older phones / http pages
    $("cap-copy").textContent = "✅ Copied!";
  };
})();
