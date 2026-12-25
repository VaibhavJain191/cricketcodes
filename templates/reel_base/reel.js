/* ==========================================================================
   CRICKET IG STUDIO — HYPERFRAMES GSAP TIMELINE CONTROLLER
   Reads output/plan.json & output/timestamps.json (or inline data.js)
   Registers a paused deterministic timeline at window.__timelines["cricket-reel"]
   ========================================================================== */

(function () {
  "use strict";

  const COMP_ID = "cricket-reel";
  const DEFAULT_PLAN = {
    title: "Cricket Breaking Update",
    tag: "BREAKING CRICKET",
    duration_seconds: 20,
    hook_line: "Run pipeline/fetch_news.py and pipeline/run_agents.py to load today's top story.",
    script: "Run the cricket news pipeline to populate your verified script and word timestamps.",
    scenes: [
      { id: "scene-hook", type: "hook", start: 0.0, end: 3.4, eyebrow: "BREAKING CRICKET", headline: "TODAY'S TOP STORY", subline: "Multi-source verified update." },
      { id: "scene-story", type: "story", start: 3.4, end: 9.8, eyebrow: "VERIFIED REPORT", headline: "WHAT HAPPENED", subline: "Facts cross-checked across independent cricket feeds." },
      { id: "scene-stats", type: "stats", start: 9.8, end: 16.2, eyebrow: "BY THE NUMBERS", headline: "MATCH DATA", subline: "Key metrics animated on screen." },
      { id: "scene-outro", type: "cta", start: 16.2, end: 20.0, eyebrow: "FAN DEBATE", headline: "YOUR VERDICT?", subline: "What's your take? Drop it in the comments." }
    ],
    stats: [
      { label: "KEY FIGURE", value: "5/42", bar_pct: 90, subtext: "Match-defining spell", accent: true },
      { label: "VERIFIED SOURCES", value: "2/2", bar_pct: 82, subtext: "Independent RSS cross-check", accent: false }
    ],
    sources: ["ESPNcricinfo", "BBC Cricket"],
    source_urls: []
  };

  async function loadJson(path, fallback) {
    try {
      const resp = await fetch(path, { cache: "no-store" });
      if (!resp.ok) return fallback;
      return await resp.json();
    } catch (_) {
      return fallback;
    }
  }

  function chunkWords(words, size) {
    const groups = [];
    for (let i = 0; i < words.length; i += size) {
      groups.push(words.slice(i, i + size));
    }
    return groups;
  }

  function escapeHtml(str) {
    return String(str || "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  const OUTRO_BUFFER_SECONDS = 0.8;

  function computeSyncedDuration(plan, timestamps) {
    const tsDuration = Number(timestamps && timestamps.duration_seconds) || 0;
    const words = timestamps && Array.isArray(timestamps.words) ? timestamps.words : [];
    const lastWordEnd = words.length ? Number(words[words.length - 1].end) || 0 : 0;
    const voiceDuration = Math.max(tsDuration, lastWordEnd);
    if (voiceDuration > 0) {
      return Number((voiceDuration + OUTRO_BUFFER_SECONDS).toFixed(2));
    }
    return Number((Number(plan.duration_seconds) || 20).toFixed(2));
  }

  function scaleScenes(scenes, targetDuration, fallbackBase) {
    if (!Array.isArray(scenes) || !scenes.length) return [];
    const maxEnd = Math.max(...scenes.map((s) => Number(s.end) || 0));
    const baseDuration = maxEnd > 0 ? maxEnd : Math.max(1, fallbackBase || 20);
    const scale = targetDuration / baseDuration;

    const scaled = [];
    scenes.forEach((scene, idx) => {
      let start = Number(((Number(scene.start) || 0) * scale).toFixed(2));
      let end =
        idx === scenes.length - 1
          ? targetDuration
          : Number(((Number(scene.end) || 0) * scale).toFixed(2));
      if (scaled.length && start < scaled[scaled.length - 1].end) {
        start = scaled[scaled.length - 1].end;
      }
      if (end < start + 0.5) {
        end = Number(Math.min(targetDuration, start + 0.5).toFixed(2));
      }
      scaled.push({ ...scene, start, end });
    });
    return scaled;
  }

  function renderDOM(plan, timestamps) {
    const root = document.getElementById("root");
    const duration = computeSyncedDuration(plan, timestamps);
    root.setAttribute("data-duration", String(duration));

    // Header
    const badgeText = document.getElementById("badge-text");
    if (badgeText) badgeText.textContent = plan.tag || "BREAKING CRICKET";

    const sources = Array.isArray(plan.sources) && plan.sources.length ? plan.sources : ["ESPNcricinfo", "BBC Cricket"];
    const headerMeta = document.getElementById("header-meta");
    if (headerMeta) headerMeta.textContent = `${sources.length} VERIFIED SOURCES`;

    // Proportionally scale scene timings to match voiceover duration + 0.8s buffer
    const rawScenes = Array.isArray(plan.scenes) && plan.scenes.length ? plan.scenes : DEFAULT_PLAN.scenes;
    const scenes = scaleScenes(rawScenes, duration, Number(plan.duration_seconds) || 20);
    const byType = (type, fallback) => scenes.find((s) => s.type === type) || fallback;

    const hook = byType("hook", scenes[0] || DEFAULT_PLAN.scenes[0]);
    const story = byType("story", scenes[1] || DEFAULT_PLAN.scenes[1]);
    const statsScene = byType("stats", scenes[2] || DEFAULT_PLAN.scenes[2]);
    const outro = byType("cta", scenes[3] || DEFAULT_PLAN.scenes[3]);

    // Sync HTML data-start/data-duration attributes on scene clips
    const clipMap = [
      ["scene-hook", hook],
      ["scene-story", story],
      ["scene-stats", statsScene],
      ["scene-outro", outro],
    ];
    clipMap.forEach(([elemId, scene]) => {
      const el = document.getElementById(elemId);
      if (!el || !scene) return;
      const start = Number(scene.start) || 0;
      const dur = Math.max(0.5, Number(((Number(scene.end) || duration) - start).toFixed(2)));
      el.setAttribute("data-start", String(start));
      el.setAttribute("data-duration", String(dur));
    });

    document.getElementById("hook-eyebrow").textContent = hook.eyebrow || "BREAKING CRICKET";
    document.getElementById("hook-headline").textContent = hook.headline || plan.title;
    document.getElementById("hook-subline").textContent = hook.subline || plan.hook_line || "";

    document.getElementById("story-eyebrow").textContent = story.eyebrow || "VERIFIED REPORT";
    document.getElementById("story-headline").textContent = story.headline || "WHAT HAPPENED";
    document.getElementById("story-subline").textContent = story.subline || "";

    const sourceContainer = document.getElementById("story-sources");
    sourceContainer.innerHTML = sources
      .map((s) => `<span class="source-chip"><span class="check">✓</span>${escapeHtml(s)}</span>`)
      .join("");

    document.getElementById("stats-eyebrow").textContent = statsScene.eyebrow || "BY THE NUMBERS";
    document.getElementById("stats-headline").textContent = statsScene.headline || "MATCH DATA";

    const statsList = Array.isArray(plan.stats) && plan.stats.length ? plan.stats : DEFAULT_PLAN.stats;
    const statsContainer = document.getElementById("stats-container");
    statsContainer.innerHTML = statsList
      .map((st, idx) => {
        const pct = Math.max(10, Math.min(100, Number(st.bar_pct) || 75));
        const isAccent = Boolean(st.accent || idx === 0);
        return `
          <div class="stat-card ${isAccent ? "accent" : ""}" id="stat-card-${idx}">
            <div class="stat-card-inner">
              <div class="stat-top-row">
                <span class="stat-label">${escapeHtml(st.label)}</span>
                <span class="stat-pct-tag">${pct}%</span>
              </div>
              <div class="stat-value ${isAccent ? "lime" : ""}">${escapeHtml(st.value)}</div>
              <div class="stat-bar-track">
                <div class="stat-bar-fill ${isAccent ? "" : "secondary"}" id="stat-bar-${idx}" data-pct="${pct}"></div>
              </div>
              <div class="stat-subtext">${escapeHtml(st.subtext || "")}</div>
            </div>
          </div>
        `;
      })
      .join("");

    document.getElementById("outro-eyebrow").textContent = outro.eyebrow || "FAN DEBATE";
    document.getElementById("outro-headline").textContent = outro.headline || "YOUR VERDICT?";
    document.getElementById("outro-subline").textContent = outro.subline || plan.debate_prompt || "";
    document.getElementById("outro-sources").textContent = `Sources: ${sources.join(" • ")}`;

    // Kinetic Word-by-Word Captions
    const words = timestamps && Array.isArray(timestamps.words) ? timestamps.words : [];
    const captionLine = document.getElementById("caption-line");
    const groups = chunkWords(words, 5);
    captionLine.innerHTML = groups
      .map((group, gIdx) => {
        const spans = group
          .map(
            (w, wIdx) =>
              `<span class="caption-word" id="cw-${gIdx}-${wIdx}">${escapeHtml(w.word)}</span>`
          )
          .join("");
        return `<div class="caption-group" id="cg-${gIdx}">${spans}</div>`;
      })
      .join("");

    return { duration, scenes: [hook, story, statsScene, outro], statsList, groups };
  }

  function buildTimeline(meta) {
    const tl = gsap.timeline({ paused: true });
    const { duration, scenes, statsList, groups } = meta;

    // 1. Global top progress bar
    tl.fromTo(
      "#progress-fill",
      { scaleX: 0 },
      { scaleX: 1, duration: duration, ease: "none" },
      0
    );

    // Subtle header entry & logo settle
    tl.fromTo(
      ".reel-header",
      { opacity: 0, y: -24 },
      { opacity: 1, y: 0, duration: 0.45, ease: "power3.out" },
      0
    );
    tl.fromTo(
      ".brand-logo-slot",
      { opacity: 0, scale: 0.85 },
      { opacity: 1, scale: 1, duration: 0.5, ease: "back.out(1.6)" },
      0.05
    );

    // Scene helper
    function enterScene(id, start, end) {
      const sel = `#${id}`;
      tl.set(sel, { visibility: "visible" }, start);
      tl.fromTo(
        sel,
        { opacity: 0, y: 42 },
        { opacity: 1, y: 0, duration: 0.42, ease: "power3.out" },
        start
      );
      if (end < duration) {
        tl.to(
          sel,
          { opacity: 0, y: -30, duration: 0.32, ease: "power2.in" },
          Math.max(start + 0.5, end - 0.32)
        );
        tl.set(sel, { visibility: "hidden" }, end);
      }
    }

    const [hook, story, statsScene, outro] = scenes;

    // Scene 1: Hook
    enterScene("scene-hook", Number(hook.start) || 0, Number(hook.end) || 3.4);
    tl.fromTo(
      "#hook-divider",
      { scaleX: 0 },
      { scaleX: 1, duration: 0.48, ease: "power4.out" },
      (Number(hook.start) || 0) + 0.22
    );

    // Scene 2: Story
    const storyStart = Number(story.start) || 3.4;
    enterScene("scene-story", storyStart, Number(story.end) || 9.8);
    tl.fromTo(
      "#story-card",
      { opacity: 0, scale: 0.94, y: 28 },
      { opacity: 1, scale: 1, y: 0, duration: 0.5, ease: "power3.out" },
      storyStart + 0.14
    );

    // Scene 3: Animated Cricket Stat Bars
    const statsStart = Number(statsScene.start) || 9.8;
    enterScene("scene-stats", statsStart, Number(statsScene.end) || 16.2);
    statsList.forEach((st, idx) => {
      const cardDelay = statsStart + 0.18 + idx * 0.28;
      const pct = Math.max(0.1, Math.min(1, (Number(st.bar_pct) || 75) / 100));
      tl.fromTo(
        `#stat-card-${idx}`,
        { opacity: 0, x: -46 },
        { opacity: 1, x: 0, duration: 0.46, ease: "power3.out" },
        cardDelay
      );
      tl.fromTo(
        `#stat-bar-${idx}`,
        { scaleX: 0 },
        { scaleX: pct, duration: 0.85, ease: "power3.out" },
        cardDelay + 0.18
      );
    });

    // Scene 4: Outro / Fan Debate
    const outroStart = Number(outro.start) || 16.2;
    enterScene("scene-outro", outroStart, duration);
    tl.fromTo(
      "#outro-card",
      { opacity: 0, scale: 0.92, y: 28 },
      { opacity: 1, scale: 1, y: 0, duration: 0.48, ease: "back.out(1.35)" },
      outroStart + 0.16
    );

    // 5. Kinetic Word-by-Word Captions
    groups.forEach((group, gIdx) => {
      if (!group.length) return;
      const gStart = Math.max(0, Number(group[0].start) || 0);
      const gEnd = Math.min(duration, (Number(group[group.length - 1].end) || gStart + 0.5) + 0.18);
      const gSel = `#cg-${gIdx}`;

      tl.set(gSel, { visibility: "visible" }, gStart);
      tl.fromTo(
        gSel,
        { opacity: 0, y: 18 },
        { opacity: 1, y: 0, duration: 0.14, ease: "power2.out" },
        gStart
      );

      group.forEach((w, wIdx) => {
        const wStart = Math.max(0, Number(w.start) || gStart);
        const wEnd = Math.max(wStart + 0.08, Number(w.end) || wStart + 0.25);
        const wSel = `#cw-${gIdx}-${wIdx}`;

        tl.to(
          wSel,
          { color: "#B8FF00", scale: 1.09, duration: 0.08, ease: "power2.out" },
          wStart
        );
        tl.to(
          wSel,
          { color: "#FFFFFF", scale: 1.0, duration: 0.1, ease: "power2.out" },
          wEnd
        );
      });

      tl.to(gSel, { opacity: 0, duration: 0.1, ease: "power1.in" }, Math.max(gStart + 0.2, gEnd - 0.1));
      tl.set(gSel, { visibility: "hidden" }, gEnd);
    });

    // Register for HyperFrames deterministic capture
    window.__timelines = window.__timelines || {};
    window.__timelines[COMP_ID] = tl;
    window.__hfReady = true;
    return tl;
  }

  async function init() {
    const plan = window.__PLAN_DATA__ || (await loadJson("../../output/plan.json", DEFAULT_PLAN));
    const timestamps = window.__TIMESTAMPS_DATA__ || (await loadJson("../../output/timestamps.json", { words: [] }));
    const meta = renderDOM(plan, timestamps);
    const tl = buildTimeline(meta);

    // Optional live browser preview fallback when opened directly with ?preview=1
    if (window.location.search.includes("preview=1")) {
      tl.play(0);
    }
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})();
