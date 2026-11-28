// Timestamped transcript panel under the download results.
(() => {
  const $ = (id) => document.getElementById(id);
  let ctx = null;      // {data, index, video}
  let result = null;   // last transcript job result
  let running = false;

  function setError(msg) { $("tr-error").textContent = msg || ""; $("tr-error").hidden = !msg; }

  function fmt(sec) {
    sec = Math.max(0, Math.floor(sec));
    const h = Math.floor(sec / 3600), m = Math.floor((sec % 3600) / 60), s = sec % 60;
    const mm = String(m).padStart(2, "0"), ss = String(s).padStart(2, "0");
    return h ? `${h}:${mm}:${ss}` : `${mm}:${ss}`;
  }

  function english() { return $("tr-en").checked && result && result.txt_en; }

  function sourceLabel(r) {
    if (r.source === "youtube-manual") return `YouTube subtitles · ${r.language}`;
    if (r.source === "youtube-auto") return `YouTube auto-captions · ${r.language}`;
    return "Transcribed by " + r.source.replace("gemini:", "");
  }

  function renderLines() {
    const list = $("tr-lines");
    list.replaceChildren();
    const video = ctx && ctx.video;
    for (const seg of result.segments) {
      const li = document.createElement("li");
      const t = document.createElement("time");
      t.textContent = fmt(seg.start);
      const span = document.createElement("span");
      span.textContent = (english() && seg.english) || seg.text;
      li.append(t, span);
      li.dataset.start = seg.start;
      li.dataset.end = seg.end;
      if (video) {
        li.className = "seekable";
        li.title = "Jump to " + fmt(seg.start);
        li.onclick = () => { video.currentTime = seg.start; video.play().catch(() => {}); };
      }
      list.append(li);
    }
    if (!result.segments.length) list.append(Object.assign(document.createElement("li"), { textContent: "No speech found." }));
  }

  // highlight the line being played
  function follow() {
    const video = ctx && ctx.video;
    if (!video) return;
    video.ontimeupdate = () => {
      const now = video.currentTime;
      for (const li of $("tr-lines").children) {
        const on = now >= +li.dataset.start && now < +li.dataset.end;
        if (on && !li.classList.contains("now")) li.scrollIntoView({ block: "nearest", behavior: "smooth" });
        li.classList.toggle("now", on);
      }
    };
  }

  function showResult(r) {
    result = r;
    $("tr-source").textContent = sourceLabel(r);
    const isYt = ctx.data.platform === "youtube";
    // YouTube: language picker (manual subtitle languages) + option to use Gemini instead
    const sel = $("tr-lang");
    sel.replaceChildren();
    if (r.source.startsWith("youtube") && r.languages.length > 1) {
      r.languages.forEach((l) => sel.append(new Option(l, l, false, l === r.language)));
      sel.hidden = false;
    } else sel.hidden = true;
    $("tr-gemini").hidden = !(isYt && r.source.startsWith("youtube"));
    $("tr-en-wrap").hidden = !r.txt_en;
    $("tr-translate").hidden = !r.source.startsWith("gemini") || !!r.txt_en;
    renderLines();
    follow();
  }

  async function run(opts = {}) {
    if (running) return;
    running = true;
    setError("");
    $("tr-progress").hidden = false;
    $("tr-stage").textContent = "Starting…";
    $("tr-lines").replaceChildren();
    try {
      const res = await fetch("/api/transcript", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ token: ctx.data.token, index: ctx.index, source: opts.source || "auto",
                               lang: opts.lang || null, translate: !!opts.translate }),
      });
      let job = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(job.detail || `Request failed (${res.status})`);
      while (job.status === "queued" || job.status === "running") {
        await new Promise((r) => setTimeout(r, 1500));
        const r = await fetch("/api/jobs/" + job.id);
        job = await r.json();
        if (!r.ok) throw new Error(job.detail || "Transcript job failed");
        $("tr-stage").textContent = job.stage + "…";
      }
      if (job.status === "error") throw new Error(job.error);
      if (opts.translate) $("tr-en").checked = true;
      showResult(job.result);
    } catch (err) {
      setError(err.message);
    } finally {
      $("tr-progress").hidden = true;
      running = false;
    }
  }

  // Copy to clipboard. navigator.clipboard only works on https/localhost pages, so fall back to
  // a hidden textarea + execCommand (works on phones opening the app by its http://192.168... address).
  async function copyText(text, btn, label) {
    let ok = false;
    try { await navigator.clipboard.writeText(text); ok = true; } catch {}
    if (!ok) {
      const ta = Object.assign(document.createElement("textarea"), { value: text, readOnly: true });
      ta.style.cssText = "position:fixed;top:0;left:0;opacity:0";
      document.body.append(ta);
      ta.focus(); ta.select(); ta.setSelectionRange(0, text.length);  // iOS needs setSelectionRange
      try { ok = document.execCommand("copy"); } catch {}
      ta.remove();
    }
    btn.textContent = ok ? "✅ Copied!" : "⚠️ Copy blocked: select the text below";
    setTimeout(() => { btn.textContent = label; }, 1800);
  }

  function lines(withTimes) {
    const en = english();
    return result.segments.map((s) => {
      const text = (en && s.english) || s.text;
      return withTimes ? `[${fmt(s.start)}] ${text}` : text;
    }).join("\n");
  }

  $("tr-copy").onclick = () => result && copyText(lines(true), $("tr-copy"), "📋 Copy transcript");
  $("tr-copy-plain").onclick = () => result && copyText(lines(false), $("tr-copy-plain"), "📋 Copy text only");
  $("tr-en").onchange = () => result && renderLines();
  $("tr-lang").onchange = () => run({ lang: $("tr-lang").value });
  $("tr-gemini").onclick = () => run({ source: "gemini" });
  $("tr-translate").onclick = () => run({ source: "gemini", translate: true });

  window.openTranscript = (data, index, video) => {
    ctx = { data, index, video };
    result = null;
    for (const id of ["tr-lang", "tr-gemini", "tr-translate", "tr-en-wrap"]) $(id).hidden = true;
    $("tr-en").checked = false;
    $("tr-source").textContent = data.items.length > 1 ? `Item ${index + 1}` : "";
    $("transcript").hidden = false;
    $("transcript").scrollIntoView({ behavior: "smooth", block: "start" });
    run();
  };
  window.resetTranscript = () => { $("transcript").hidden = true; ctx = result = null; };
})();
