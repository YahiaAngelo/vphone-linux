(() => {
  const reduce = window.matchMedia("(prefers-reduced-motion: reduce)").matches;

  // Nav border on scroll
  const nav = document.querySelector(".nav");
  const onScroll = () => nav && nav.classList.toggle("scrolled", window.scrollY > 8);
  window.addEventListener("scroll", onScroll, { passive: true });
  onScroll();

  // Reveal on scroll
  const io = new IntersectionObserver((entries) => {
    entries.forEach((e) => {
      if (e.isIntersecting) { e.target.classList.add("in"); io.unobserve(e.target); }
    });
  }, { threshold: 0.12 });
  document.querySelectorAll(".reveal").forEach((el) => io.observe(el));

  // Hero phone slideshow (legacy)
  const screen = document.querySelector(".phone-screen");
  if (screen && screen.querySelector("img")) {
    const imgs = [...screen.querySelectorAll("img")];
    const dots = document.querySelector(".dots");
    let i = 0, timer;
    const show = (n) => {
      imgs[i].classList.remove("on");
      dots && dots.children[i].classList.remove("on");
      i = (n + imgs.length) % imgs.length;
      imgs[i].classList.add("on");
      dots && dots.children[i].classList.add("on");
    };
    if (dots) {
      imgs.forEach((img, n) => {
        const b = document.createElement("button");
        b.setAttribute("aria-label", img.alt);
        if (n === 0) b.classList.add("on");
        b.addEventListener("click", () => { show(n); restart(); });
        dots.appendChild(b);
      });
    }
    const restart = () => { clearInterval(timer); if (!reduce) timer = setInterval(() => show(i + 1), 3600); };
    restart();
  }

  // Videos: play only while visible; stay paused for reduced motion
  const vids = [...document.querySelectorAll("video[autoplay]")];
  if (reduce) vids.forEach((v) => { v.removeAttribute("autoplay"); v.pause(); v.controls = true; });
  else {
    const vio = new IntersectionObserver((entries) => {
      entries.forEach((e) => { e.isIntersecting ? e.target.play().catch(() => {}) : e.target.pause(); });
    }, { threshold: 0.15 });
    vids.forEach((v) => vio.observe(v));
  }

  // Feature spotlight follows the cursor
  document.querySelectorAll(".feature").forEach((el) => {
    el.addEventListener("pointermove", (e) => {
      const r = el.getBoundingClientRect();
      el.style.setProperty("--mx", `${e.clientX - r.left}px`);
      el.style.setProperty("--my", `${e.clientY - r.top}px`);
    });
  });

  // Copy buttons
  document.querySelectorAll("[data-copy]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const src = btn.dataset.copy ? document.querySelector(btn.dataset.copy) : btn.parentElement.querySelector("pre");
      const text = src.dataset.text || [...src.innerText.split("\n")]
        .filter((l) => l.trim() && !l.trim().startsWith("#"))
        .map((l) => l.replace(/^\$\s?/, "").replace(/\s+#.*$/, ""))
        .join("\n");
      try { await navigator.clipboard.writeText(text); } catch { return; }
      const old = btn.textContent; btn.textContent = "Copied"; setTimeout(() => (btn.textContent = old), 1400);
    });
  });

  // Typing terminal
  const term = document.querySelector("#term");
  if (term) {
    const lines = JSON.parse(term.dataset.lines);
    const esc = (s) => s.replace(/[&<>]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;" }[c]));
    const render = (upto, partial) => {
      let html = "";
      lines.slice(0, upto).forEach((l) => { html += fmt(l, l.t) + "\n"; });
      if (partial !== undefined) html += fmt(lines[upto], partial) + '<span class="cursor"></span>';
      else html += '<span class="p">$ </span><span class="cursor"></span>';
      term.innerHTML = html;
    };
    const fmt = (l, text) => l.k === "cmd" ? `<span class="p">$ </span>${esc(text)}`
      : l.k === "out" ? `<span class="o">${esc(text)}</span>` : `<span class="c">${esc(text)}</span>`;
    const run = async () => {
      if (reduce) return render(lines.length);
      const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
      for (let n = 0; n < lines.length; n++) {
        const l = lines[n];
        if (l.k === "cmd") {
          for (let c = 1; c <= l.t.length; c++) { render(n, l.t.slice(0, c)); await sleep(28 + Math.random() * 40); }
          await sleep(420);
        } else { render(n + 1); await sleep(l.k === "out" ? 520 : 160); continue; }
      }
      render(lines.length);
    };
    const tio = new IntersectionObserver((e) => { if (e[0].isIntersecting) { tio.disconnect(); run(); } }, { threshold: 0.4 });
    tio.observe(term);
  }

  // Guide: active section in the table of contents
  const tocLinks = [...document.querySelectorAll(".toc a")];
  if (tocLinks.length) {
    const map = new Map(tocLinks.map((a) => [a.getAttribute("href").slice(1), a]));
    const sio = new IntersectionObserver((entries) => {
      entries.forEach((e) => {
        if (e.isIntersecting) {
          tocLinks.forEach((a) => a.classList.remove("active"));
          const a = map.get(e.target.id); a && a.classList.add("active");
        }
      });
    }, { rootMargin: "-20% 0px -70% 0px" });
    document.querySelectorAll(".doc section[id]").forEach((s) => sio.observe(s));
  }
})();
