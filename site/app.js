/* Music Motion Studio — scroll-motion landing
   GSAP + ScrollTrigger drive every pinned scene. Falls back to a static page
   if GSAP can't load or the visitor prefers reduced motion. */
(() => {
  "use strict";

  const $ = (s, r = document) => r.querySelector(s);
  const $$ = (s, r = document) => [...r.querySelectorAll(s)];
  const root = document.documentElement;
  const reduceMotion = matchMedia("(prefers-reduced-motion: reduce)").matches;
  const clamp = (v, a = 0, b = 1) => Math.min(b, Math.max(a, v));
  const smooth = (a, b, v) => { const t = clamp((v - a) / (b - a)); return t * t * (3 - 2 * t); };
  const lerp = (a, b, t) => a + (b - a) * t;

  /* ---------------- Shared beat clock (120 BPM) ---------------- */
  const beatEls = [];
  let beat = 0;
  const beatAt = (t) => Math.pow(1 - ((t * 2) % 1), 3);
  function registerBeat(el) { if (el) beatEls.push(el); }

  /* ---------------- Nav ---------------- */
  function initNav() {
    const header = $("#siteHeader");
    const btn = $("#menuBtn");
    const drawer = $("#drawer");
    const onScroll = () => header.classList.toggle("is-scrolled", scrollY > 24);
    addEventListener("scroll", onScroll, { passive: true });
    onScroll();

    const setOpen = (open) => {
      drawer.hidden = !open;
      btn.setAttribute("aria-expanded", String(open));
      btn.setAttribute("aria-label", open ? "메뉴 닫기" : "메뉴 열기");
      btn.querySelector("use").setAttribute("href", open ? "#i-close" : "#i-menu");
    };
    btn.addEventListener("click", () => setOpen(drawer.hidden));
    addEventListener("keydown", (e) => { if (e.key === "Escape" && !drawer.hidden) { setOpen(false); btn.focus(); } });

    // Anchor jumps: measured at click time, so pinned scenes' spacing is included.
    $$('a[href^="#"]').forEach((a) => {
      a.addEventListener("click", (e) => {
        const id = a.getAttribute("href");
        if (id.length < 2) return;
        const target = $(id);
        if (!target) return;
        e.preventDefault();
        setOpen(false);
        const top = target.getBoundingClientRect().top + scrollY;
        scrollTo({ top, behavior: reduceMotion ? "auto" : "smooth" });
        history.replaceState(null, "", id);
      });
    });

    const links = $$(".nav-links a");
    const map = new Map(links.map((a) => [a.getAttribute("href").slice(1), a]));
    const spy = new IntersectionObserver((entries) => {
      entries.forEach((e) => {
        if (!e.isIntersecting) return;
        links.forEach((a) => a.classList.remove("is-active"));
        map.get(e.target.id)?.classList.add("is-active");
      });
    }, { rootMargin: "-45% 0px -50% 0px" });
    map.forEach((_, id) => { const s = document.getElementById(id); if (s) spy.observe(s); });
  }

  /* ---------------- YouTube: muted autoplay + sound toggle ---------------- */
  const YT = "https://www.youtube.com";
  const ytCommand = (frame, func, args = []) => frame.contentWindow?.postMessage(JSON.stringify({ event: "command", func, args }), YT);

  // Videos without an explicit start time begin at their midpoint:
  // listen for the player's duration, then seek to half of it (once).
  const INITIAL_VOLUME = 40;
  const seekPending = new Set();
  const volumePending = new Set();
  addEventListener("message", (e) => {
    if (e.origin !== YT || (!seekPending.size && !volumePending.size)) return;
    let data;
    try { data = JSON.parse(e.data); } catch { return; }
    if (volumePending.size) {
      const vFrame = [...volumePending].find((f) => f.contentWindow === e.source);
      if (vFrame && (data?.event === "onReady" || data?.event === "infoDelivery")) {
        volumePending.delete(vFrame);
        ytCommand(vFrame, "setVolume", [INITIAL_VOLUME]);
      }
    }
    if (seekPending.size) {
      const frame = [...seekPending].find((f) => f.contentWindow === e.source);
      const dur = data?.info?.duration;
      if (frame && dur > 10) {
        seekPending.delete(frame);
        ytCommand(frame, "seekTo", [Math.floor(dur / 2), true]);
      }
    }
  });

  function embedUrl(id, start, muted = true) {
    const p = new URLSearchParams({
      autoplay: "1", mute: muted ? "1" : "0", playsinline: "1", controls: "0", disablekb: "1",
      rel: "0", modestbranding: "1", iv_load_policy: "3", loop: "1", playlist: id, enablejsapi: "1",
    });
    if (start) p.set("start", start);
    if (location.protocol.startsWith("http")) p.set("origin", location.origin);
    return `${YT}/embed/${encodeURIComponent(id)}?${p}`;
  }

  function loadPlayer(box, { withSound = false } = {}) {
    if (withSound) $$(".yt__sound[aria-pressed=true]").forEach((o) => o.click());
    $("iframe", box)?.remove();
    $(".yt__sound:not(.yt__sound--cta)", box)?.remove();
    const frame = document.createElement("iframe");
    frame.title = box.dataset.title || "예시 영상";
    frame.allow = "autoplay; encrypted-media; picture-in-picture";
    frame.referrerPolicy = "strict-origin-when-cross-origin";
    frame.allowFullscreen = true;
    frame.src = embedUrl(box.dataset.id, box.dataset.start, !withSound);
    volumePending.add(frame);
    if (!box.dataset.start) seekPending.add(frame);
    frame.addEventListener("load", () => {
      frame.contentWindow?.postMessage(JSON.stringify({ event: "listening", id: 1, channel: "widget" }), YT);
      ytCommand(frame, "setVolume", [INITIAL_VOLUME]);
    });
    box.prepend(frame);
    $(".yt__play", box).hidden = true;

    const sound = document.createElement("button");
    sound.type = "button";
    sound.className = "yt__sound";
    sound.setAttribute("aria-pressed", String(withSound));
    sound.textContent = withSound ? "소리 끄기" : "소리 켜기";
    sound.addEventListener("click", () => {
      const on = sound.getAttribute("aria-pressed") !== "true";
      if (on) {
        $$(".yt__sound[aria-pressed=true]").forEach((o) => o.click());
        ytCommand(frame, "setVolume", [INITIAL_VOLUME]);
      }
      ytCommand(frame, on ? "unMute" : "mute");
      if (on) ytCommand(frame, "playVideo");
      else if (box.dataset.manualSound === "true") ytCommand(frame, "pauseVideo");
      sound.setAttribute("aria-pressed", String(on));
      sound.textContent = on ? "소리 끄기" : "소리 켜기";
    });
    box.append(sound);
  }

  function initVideos() {
    const boxes = $$("[data-yt]");
    boxes.forEach((box) => {
      const manualSound = box.dataset.manualSound === "true";
      $(".yt__play", box).addEventListener("click", () => loadPlayer(box, { withSound: manualSound }));
    });
    if (!reduceMotion && "IntersectionObserver" in window) {
      const io = new IntersectionObserver((entries) => {
        entries.forEach((e) => {
          if (e.target.dataset.manualSound === "true") return;
          if (e.isIntersecting && !$("iframe", e.target)) loadPlayer(e.target);
        });
      }, { threshold: 0.35 });
      boxes.forEach((b) => {
        if (b.dataset.manualSound !== "true") io.observe(b);
      });
    }
    const stage = $("#theaterPlayer");
    $$(".pick").forEach((pick) => {
      pick.addEventListener("click", () => {
        $$(".pick").forEach((p) => { p.classList.remove("is-selected"); p.setAttribute("aria-pressed", "false"); });
        pick.classList.add("is-selected");
        pick.setAttribute("aria-pressed", "true");
        const { id, start = "", title, tag } = pick.dataset;
        Object.assign(stage.dataset, { id, start, title });
        $("#theaterTitle").textContent = title;
        $("#theaterTag").textContent = tag;
        $("#theaterLink").href = `https://www.youtube.com/watch?v=${id}${start ? `&t=${start}s` : ""}`;
        $(".yt__play img", stage).src = `https://i.ytimg.com/vi/${id}/hqdefault.jpg`;
        $(".yt__play", stage).hidden = false;
        if (!reduceMotion) loadPlayer(stage);
        if (innerWidth <= 1024) stage.scrollIntoView({ behavior: "smooth", block: "center" });
      });
    });

    // AutoMix clickable timeline: jump to (track time - 2s) with sound on
    const automixBox = $("#automixPlayer");
    const trackBtns = $$("#automixTracks .mix-track");
    if (automixBox && trackBtns.length) {
      trackBtns.forEach((btn) => {
        btn.addEventListener("click", () => {
          const sec = Number(btn.dataset.sec || 0);
          const target = Math.max(0, sec - 2);
          trackBtns.forEach((b) => b.classList.remove("is-active"));
          btn.classList.add("is-active");

          const existingFrame = $("iframe", automixBox);
          if (!existingFrame) {
            automixBox.dataset.start = String(target);
            loadPlayer(automixBox, { withSound: true });
            return;
          }
          // Mute other unmuted players, then seek & unmute this player
          $$(".yt__sound[aria-pressed=true]").forEach((o) => {
            if (!automixBox.contains(o)) o.click();
          });
          ytCommand(existingFrame, "setVolume", [INITIAL_VOLUME]);
          ytCommand(existingFrame, "seekTo", [target, true]);
          ytCommand(existingFrame, "unMute");
          ytCommand(existingFrame, "playVideo");
          const soundBtn = $(".yt__sound:not(.yt__sound--cta)", automixBox);
          if (soundBtn) {
            soundBtn.setAttribute("aria-pressed", "true");
            soundBtn.textContent = "소리 끄기";
          }
        });
      });
    }
  }

  /* ---------------- Canvas helpers ---------------- */
  function fitCanvas(canvas) {
    const dpr = Math.min(devicePixelRatio || 1, 2);
    const ctx = canvas.getContext("2d");
    const state = { w: 0, h: 0, ctx, visible: false };
    const size = () => {
      const r = canvas.getBoundingClientRect();
      state.w = r.width; state.h = r.height;
      canvas.width = Math.max(1, r.width * dpr);
      canvas.height = Math.max(1, r.height * dpr);
      ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    };
    size();
    addEventListener("resize", size, { passive: true });
    new IntersectionObserver(([e]) => { state.visible = e.isIntersecting; }).observe(canvas);
    return state;
  }

  /* Hero: audio-reactive radial visualizer (synthetic signal on the shared beat) */
  function initHeroViz() {
    const canvas = $("#heroViz");
    const c = fitCanvas(canvas);
    const BARS = 120;
    const mouse = { x: 0.5, y: 0.5, tx: 0.5, ty: 0.5 };
    addEventListener("pointermove", (e) => { mouse.tx = e.clientX / innerWidth; mouse.ty = e.clientY / innerHeight; }, { passive: true });

    // Short ramp-up (0.2s) so the bars rise instead of popping in.
    const ramp = { v: 0 };
    window.gsap?.to(ramp, { v: 1, duration: 0.2, ease: "power1.out", delay: 0.05 });
    if (!window.gsap) ramp.v = 1;

    return (t) => {
      if (!c.visible) return;
      const { ctx, w, h } = c;
      const g = ramp.v;
      mouse.x = lerp(mouse.x, mouse.tx, 0.05);
      mouse.y = lerp(mouse.y, mouse.ty, 0.05);
      ctx.clearRect(0, 0, w, h);
      const cx = w * (0.5 + (mouse.x - 0.5) * 0.04);
      const cy = h * (0.5 + (mouse.y - 0.5) * 0.04);
      const R = Math.min(w, h) * (0.3 + beat * 0.015);
      ctx.lineCap = "round";
      for (let i = 0; i < BARS; i++) {
        const a = (i / BARS) * Math.PI * 2 - Math.PI / 2 + t * 0.06;
        const n = Math.abs(Math.sin(i * 0.31 + t * 1.7) * Math.sin(i * 0.09 - t * 0.9 + 1.3));
        const amp = (0.12 + n * (0.55 + beat * 0.6)) * R * 0.9 * g;
        const x1 = cx + Math.cos(a) * R, y1 = cy + Math.sin(a) * R;
        const x2 = cx + Math.cos(a) * (R + amp), y2 = cy + Math.sin(a) * (R + amp);
        const hue = 165 + (i / BARS) * 140; // mint -> violet -> pink
        ctx.strokeStyle = `hsla(${hue}, 85%, ${62 + beat * 10}%, ${(0.35 + n * 0.55) * g})`;
        ctx.lineWidth = Math.max(2, (R * Math.PI * 2) / BARS * 0.5);
        ctx.beginPath(); ctx.moveTo(x1, y1); ctx.lineTo(x2, y2); ctx.stroke();
      }
      // inner ring
      ctx.strokeStyle = `rgba(166,231,212,${(0.2 + beat * 0.35) * g})`;
      ctx.lineWidth = 1.5;
      ctx.beginPath(); ctx.arc(cx, cy, R * (0.9 - beat * 0.03), 0, Math.PI * 2); ctx.stroke();
    };
  }

  /* AutoMix: two waveforms crossfading with scroll progress */
  function initMixViz(mix) {
    const canvas = $("#mixCanvas");
    const c = fitCanvas(canvas);
    const N = 150;
    const noise = (i) => 0.3 + 0.7 * Math.abs(Math.sin(i * 0.37) * Math.sin(i * 0.113 + 1.3));
    const noiseB = (i) => 0.3 + 0.7 * Math.abs(Math.sin(i * 0.29 + 2) * Math.sin(i * 0.17 + 0.4));

    return (t) => {
      if (!c.visible) return;
      const { ctx, w, h } = c;
      const p = mix.p;
      ctx.clearRect(0, 0, w, h);
      const mid = h * 0.52;
      const gap = w / N;
      const play = lerp(0.12, 0.88, p);
      const o0 = 0.34, o1 = 0.66;

      // overlap zone
      ctx.fillStyle = "rgba(255,255,255,0.035)";
      ctx.fillRect(w * o0, h * 0.14, w * (o1 - o0), h * 0.76);
      ctx.strokeStyle = "rgba(255,255,255,0.18)";
      ctx.setLineDash([4, 6]);
      ctx.strokeRect(w * o0, h * 0.14, w * (o1 - o0), h * 0.76);
      ctx.setLineDash([]);

      for (let i = 0; i < N; i++) {
        const f = i / N;
        const wa = f < o0 ? 1 : f > o1 ? 0 : 1 - (f - o0) / (o1 - o0);
        const wb = 1 - wa;
        const played = f < play ? 1 : 0.38;
        const wob = 0.88 + 0.12 * Math.sin(t * 5 + i * 0.5) * (0.5 + beat);
        const x = i * gap + gap / 2;
        const maxH = h * 0.36;
        if (wa > 0.02) {
          const bh = noise(i) * maxH * wa * wob;
          ctx.fillStyle = `rgba(95,240,208,${0.85 * played * wa})`;
          ctx.fillRect(x - gap * 0.3, mid - bh, gap * 0.6, bh);
        }
        if (wb > 0.02) {
          const bh = noiseB(i) * maxH * wb * wob;
          ctx.fillStyle = `rgba(139,124,255,${0.9 * played * wb})`;
          ctx.fillRect(x - gap * 0.3, mid, gap * 0.6, bh);
        }
      }
      // playhead
      const px = w * play;
      ctx.fillStyle = "#fff";
      ctx.fillRect(px - 1, h * 0.08, 2, h * 0.84);
      ctx.beginPath(); ctx.arc(px, h * 0.08, 5, 0, Math.PI * 2); ctx.fill();
    };
  }

  /* ---------------- Text splitting ---------------- */
  function splitChars(el) {
    const text = el.textContent;
    el.setAttribute("aria-hidden", "true");
    el.textContent = "";
    return [...text].map((ch) => {
      const s = document.createElement("span");
      s.className = "ch"; s.textContent = ch;
      el.append(s);
      return s;
    });
  }

  function splitWords(el, cls) {
    const out = [];
    const walk = (node) => {
      [...node.childNodes].forEach((n) => {
        if (n.nodeType === 3) {
          const frag = document.createDocumentFragment();
          n.textContent.split(/(\s+)/).forEach((tok) => {
            if (!tok) return;
            if (!tok.trim()) return frag.append(tok);
            const s = document.createElement("span");
            s.className = cls; s.textContent = tok;
            out.push(s); frag.append(s);
          });
          n.replaceWith(frag);
        } else if (n.nodeType === 1) walk(n);
      });
    };
    walk(el);
    return out;
  }

  /* ---------------- GSAP scenes ---------------- */
  function initScenes(drawHero) {
    const { gsap, ScrollTrigger } = window;
    gsap.registerPlugin(ScrollTrigger);

    // Global scroll progress hairline
    const bar = $("#progressBar");
    ScrollTrigger.create({ start: 0, end: "max", onUpdate: (s) => { bar.style.transform = `scaleX(${s.progress})`; } });

    /* Scene 1 — hero */
    const chars = $$("[data-split]").flatMap(splitChars);
    gsap.set(".hero__window", { opacity: 0 });
    const intro = gsap.timeline({ defaults: { ease: "power4.out" } });
    intro
      .from("#heroEyebrow", { y: 20, opacity: 0, duration: 0.8 })
      .from(chars, { yPercent: 115, rotate: 9, opacity: 0, duration: 1.1, stagger: 0.045 }, 0.1)
      .from("#heroTag", { y: 24, opacity: 0, duration: 0.9 }, 0.8)
      .from("#heroCta .btn", { y: 24, opacity: 0, duration: 0.8, stagger: 0.1 }, 0.95)
      .from("#scrollCue", { opacity: 0, duration: 1 }, 1.3);

    const heroTl = gsap.timeline({
      scrollTrigger: { trigger: "#top", start: "top top", end: "+=85%", pin: true, scrub: 0.2, anticipatePin: 1 },
    });
    heroTl
      .to("#scrollCue, #heroCta, #heroTag", { opacity: 0, y: -30, duration: 0.18, ease: "none" }, 0)
      .to(".kinetic__line", { yPercent: -18, scale: 1.18, opacity: 0, stagger: 0.04, duration: 0.5, ease: "power2.in" }, 0.05)
      .to("#heroEyebrow", { opacity: 0, duration: 0.15 }, 0)
      .set("#heroCopy", { pointerEvents: "none" }, 0.2)
      .to("#heroViz", { scale: 1.35, opacity: 0.45, duration: 1, ease: "none" }, 0)
      .fromTo("#heroWindow",
        { opacity: 0, y: "70vh", rotateX: 40, scale: 0.68 },
        { opacity: 1, y: 0, rotateX: 0, scale: 1, duration: 0.75, ease: "power2.out" }, 0.25)
      .to("#heroWindow", { scale: 1.04, duration: 0.2, ease: "none" }, 0.95);

    /* Ticker */
    $$(".ticker__row").forEach((row) => {
      const dir = Number(row.dataset.dir);
      gsap.fromTo(row, { xPercent: dir < 0 ? 0 : -48 }, {
        xPercent: dir < 0 ? -48 : 0, ease: "none",
        scrollTrigger: { trigger: ".ticker", start: "top bottom", end: "bottom top", scrub: 0.4 },
      });
    });

    /* Scene 2 — manifesto */
    const words = splitWords($("#manifestoText"), "w");
    gsap.to(words, {
      opacity: 1, y: 0, stagger: 0.12, ease: "none",
      scrollTrigger: { trigger: ".manifesto", start: "top 75%", end: "bottom 55%", scrub: true },
    });
    gsap.from(words, { y: 18, stagger: 0.12, ease: "none", scrollTrigger: { trigger: ".manifesto", start: "top 75%", end: "bottom 55%", scrub: true } });

    /* Generic reveals */
    gsap.utils.toArray("[data-reveal]").forEach((el) => {
      gsap.from(el, { y: 50, opacity: 0, duration: 0.9, ease: "power3.out", scrollTrigger: { trigger: el, start: "top 88%", once: true } });
    });

    const mm = gsap.matchMedia();

    /* Scene 3 — horizontal features */
    mm.add("(min-width: 901px)", () => {
      const track = $("#hsTrack");
      const dist = () => track.scrollWidth - innerWidth;
      const tween = gsap.to(track, {
        x: () => -dist(), ease: "none",
        scrollTrigger: {
          trigger: "#features", start: "top top", end: () => "+=" + Math.round(dist() * 0.45), pin: ".hs__pin", scrub: 0.25,
          invalidateOnRefresh: true, anticipatePin: 1,
          onUpdate: (s) => { $("#hsBar").style.transform = `scaleX(${s.progress})`; },
        },
      });
      $$(".panel-card").forEach((card) => {
        gsap.from(card, {
          rotateY: -24, scale: 0.9, opacity: 0.35, ease: "none", transformPerspective: 1200,
          scrollTrigger: { trigger: card, containerAnimation: tween, start: "left 105%", end: "left 55%", scrub: true },
        });
      });
      gsap.from(".hs__head", { x: -40, opacity: 0, scrollTrigger: { trigger: "#features", start: "top 70%", end: "top 20%", scrub: true } });
    });
    mm.add("(max-width: 900px)", () => {
      gsap.utils.toArray(".panel-card").forEach((card) => {
        gsap.from(card, { y: 60, opacity: 0, duration: 0.8, ease: "power3.out", scrollTrigger: { trigger: card, start: "top 88%", once: true } });
      });
    });

    /* Scene 4 — lyrics karaoke */
    const lines = $$("[data-line]");
    const lineWords = lines.map((l) => splitWords(l, "lw"));
    const clock = $("#lyricClock");
    const lbar = $("#lyricBar");
    const fmt = (s) => `${String(Math.floor(s / 60)).padStart(2, "0")}:${String(Math.floor(s % 60)).padStart(2, "0")}`;
    const lyricTl = gsap.timeline({
      scrollTrigger: {
        trigger: "#lyrics", start: "top top", end: "+=110%", pin: ".lyrics__pin", scrub: 0.2, anticipatePin: 1,
        onUpdate: (s) => { clock.textContent = fmt(s.progress * 200); lbar.style.transform = `scaleX(${s.progress})`; },
      },
    });
    lyricTl.fromTo("#lyricLines", { y: "10vh" }, { y: "-8vh", ease: "none", duration: 1 }, 0);
    lines.forEach((line, i) => {
      const at = i * 0.23;
      lyricTl.to(lineWords[i], { color: "#f4f7f6", textShadow: "0 0 34px rgba(95,240,208,.65)", stagger: 0.035, duration: 0.07, ease: "none" }, at);
      lyricTl.to(lineWords[i], { textShadow: "0 0 0 rgba(95,240,208,0)", duration: 0.05, ease: "none" }, at + 0.17);
      lyricTl.to(line, { opacity: 0.38, duration: 0.06, ease: "none" }, at + 0.21);
    });

    /* Scene 5 — workflow */
    mm.add("(min-width: 901px)", () => {
      const steps = $$("#wfSteps li");
      const imgs = $$(".wf__img");
      let cur = -1;
      const set = (i) => {
        if (i === cur) return;
        cur = i;
        steps.forEach((s, n) => s.classList.toggle("is-active", n === i));
        imgs.forEach((im, n) => { im.classList.toggle("is-active", n === i); im.classList.toggle("is-past", n < i); });
      };
      set(0);
      const st = ScrollTrigger.create({
        trigger: "#workflow", start: "top top", end: "+=125%", pin: ".wf__pin", anticipatePin: 1,
        onUpdate: (s) => set(Math.min(3, Math.floor(s.progress * 4))),
      });
      // Clicking a step jumps to the middle of that step's scroll range.
      const go = (i) => {
        const top = st.start + (st.end - st.start) * ((i + 0.5) / 4);
        scrollTo({ top, behavior: reduceMotion ? "auto" : "smooth" });
      };
      const cleanups = steps.map((li, i) => {
        const click = () => go(i);
        const key = (e) => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); go(i); } };
        li.tabIndex = 0;
        li.setAttribute("role", "button");
        li.addEventListener("click", click);
        li.addEventListener("keydown", key);
        return () => {
          li.removeEventListener("click", click);
          li.removeEventListener("keydown", key);
          li.removeAttribute("role");
          li.removeAttribute("tabindex");
        };
      });
      return () => cleanups.forEach((fn) => fn());
    });
    // Stacked layout (<=900px): jump to the matching screenshot.
    mm.add("(max-width: 900px)", () => {
      const steps = $$("#wfSteps li");
      const imgs = $$(".wf__img");
      const off = steps.map((li, i) => {
        const click = () => imgs[i].scrollIntoView({ behavior: "smooth", block: "center" });
        li.style.cursor = "pointer";
        li.addEventListener("click", click);
        return () => { li.removeEventListener("click", click); li.style.cursor = ""; };
      });
      return () => off.forEach((fn) => fn());
    });

    /* Scene 6 — AutoMix */
    const mix = { p: 0 };
    const drawMix = initMixViz(mix);
    const phases = $$("#mixPhases li");
    const bands = { hi: $('[data-band="hi"]'), mid: $('[data-band="mid"]'), lo: $('[data-band="lo"]') };
    const mixUpdate = () => {
      const p = mix.p;
      bands.hi.style.setProperty("--p", `${100 * (1 - smooth(0.25, 0.5, p))}%`);
      bands.mid.style.setProperty("--p", `${100 * (1 - smooth(0.4, 0.75, p))}%`);
      bands.lo.style.setProperty("--p", `${100 * (1 - smooth(0.52, 0.58, p))}%`);
      const idx = p < 0.22 ? 0 : p < 0.5 ? 1 : p < 0.78 ? 2 : 3;
      phases.forEach((li, n) => li.classList.toggle("is-active", n === idx));
    };
    gsap.to(mix, {
      p: 1, ease: "none", onUpdate: mixUpdate,
      scrollTrigger: { trigger: "#automix", start: "top top", end: "+=120%", pin: ".mix__pin", scrub: 0.2, anticipatePin: 1 },
    });
    mixUpdate();

    /* Scene 7 — export counters */
    const ex = { p: 0 };
    const resEl = $("#expRes"), fpsEl = $("#expFps"), barEl = $("#expBar"), pctEl = $("#expPct");
    gsap.timeline({
      scrollTrigger: { trigger: "#export", start: "top top", end: "+=85%", pin: ".exp__pin", scrub: 0.2, anticipatePin: 1 },
    })
      .to(ex, {
        p: 1, ease: "none", duration: 1,
        onUpdate: () => {
          const e = smooth(0, 0.8, ex.p);
          const wd = Math.round(lerp(1920, 3840, e) / 8) * 8;
          const ht = Math.round(lerp(1080, 2160, e) / 8) * 8;
          resEl.textContent = e > 0.995 ? "3840×2160" : `${wd}×${ht}`;
          fpsEl.textContent = Math.round(lerp(30, 60, smooth(0.1, 0.9, ex.p)));
          barEl.style.transform = `scaleX(${ex.p})`;
          pctEl.textContent = `${Math.round(ex.p * 100)}%`;
        },
      }, 0)
      .fromTo("#expShot", { y: 120, scale: 0.88, opacity: 0.2 }, { y: 0, scale: 1, opacity: 1, ease: "none", duration: 0.6 }, 0.1);

    /* Refresh after images settle so pin distances are right */
    addEventListener("load", () => ScrollTrigger.refresh());

    return { gsap, drawMix };
  }

  /* ---------------- Boot ---------------- */
  document.addEventListener("DOMContentLoaded", () => {
    initNav();
    initVideos();
    registerBeat($(".brand img"));
    registerBeat($(".kinetic__line--outline"));
    registerBeat($(".lyrics__bg"));

    const motionOK = !reduceMotion && window.gsap && window.ScrollTrigger;
    if (!motionOK) { root.classList.add("no-motion"); return; }

    const drawHero = initHeroViz();
    const { gsap, drawMix } = initScenes(drawHero);

    gsap.ticker.add((time) => {
      beat = beatAt(time);
      const v = beat.toFixed(3);
      beatEls.forEach((el) => el.style.setProperty("--beat", v));
      drawHero(time);
      drawMix(time);
    });
  });
})();
